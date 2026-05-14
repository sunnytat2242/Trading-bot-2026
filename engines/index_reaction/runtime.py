from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from math import ceil
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from config.settings import IndexReactionConfig, settings
from core.clock import market_clock
from core.models import Direction, OptionType, Regime
from data.execution import execution_broker
from engine.range_trend_regime import RangeTrendRegimeSnapshot, classify_range_trend_regime
from engine.whale_engine import whale_engine
from engines.index_reaction.corridor_engine import (
    IndexCorridorPolicy,
    build_index_iron_corridor_plan,
    build_iron_corridor_candidate,
    diagnose_iron_corridor_candidate_failure,
)
from engines.index_reaction.direction_predictor import (
    DirectionDecision as PredictorDecision,
)
from engines.index_reaction.direction_predictor import (
    DirectionPredictorInputs,
    predict_direction,
)
from engines.index_reaction.direction_telemetry import (
    append_predictor_telemetry_row,
)
from engines.index_reaction.directional_spread_engine import (
    IndexDirectionalSpreadPolicy,
    build_bear_call_spread_candidate,
    build_bull_put_spread_candidate,
    is_directional_spread_strategy,
)
from engines.index_reaction.gamma_regime import (
    GammaProvider,
    build_gamma_provider,
    refresh_gamma_snapshot_from_uw,
)
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexEntryDecision,
    IndexIronCorridorPlan,
    InterestLevel,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.index_reaction.range_premium_engine import (
    RangePremiumEvaluation,
    evaluate_range_premium_trade,
    range_premium_enabled_for_symbol,
)
from engines.index_reaction.snapshot_builder import (
    build_interest_levels,
    build_session_positioning_snapshot,
)
from engines.index_reaction.trigger_engine import explain_index_entry_trigger
from engines.options.live_selection import select_top_option_candidates
from engines.options.models import (
    DirectionDecision,
    FilterThresholds,
    MarketBias,
    OptionCandidate,
    build_option_quote_from_candidate,
    build_signal_from_candidate,
)
from engines.zero_dte.models import (
    ExitAction,
    ExitDecision,
    OptionChainQuote,
    RiskDecision,
    RiskSeverity,
    StrategyCandidate,
)
from engines.zero_dte.timing import (
    ZeroDTETimingEngine,
    ZeroDTETimingPolicy,
    zero_dte_timing_engine,
)
from execution.models import ExecutionIntent
from execution.reconciliation import broker_identity
from execution.service import execution_service
from risk.kill_switch import KillSwitch
from risk.position_sizer import calculate_position_size, max_premium_check
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import (
    index_flow_artifact_symbols,
    load_index_flow_records,
)
from services.uw_parsers import extract_ticker, resolve_strike, row_timestamp
from services.zero_dte.persistence import zero_dte_persistence
from strategy.options_policy import resolve_options_policy

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


async def _tg(text: str) -> None:
    """Fire-and-forget Telegram notification. Never raises."""
    try:
        from monitoring.telegram_alerts import telegram_alerter

        await telegram_alerter.send_message(text, alert_type="index_reaction")
    except Exception as exc:
        logger.debug("[index_reaction] Telegram notify failed: %s", exc)


ET = ZoneInfo("America/New_York")
CORRIDOR_PROFIT_TARGET_PCT = 0.50
CORRIDOR_STOP_LOSS_MULTIPLE = 1.5  # legacy fallback only — runtime now reads
# self.config.corridor_stop_loss_multiple. Kept here for any external imports
# and as the default when config can't be resolved.
CORRIDOR_ROLLBACK_RETRY_POLLS = 4
CORRIDOR_ROLLBACK_RETRY_DELAY_SECONDS = 0.5


def _snapshot_dir(config: IndexReactionConfig) -> Path:
    return Path(config.snapshot_directory)


def _parse_time_string(value: str) -> tuple[int, int]:
    hour_str, minute_str = str(value).split(":", 1)
    return int(hour_str), int(minute_str)


def _parse_time(value: str, *, fallback: time) -> time:
    try:
        hour, minute = _parse_time_string(value)
        return time(hour, minute)
    except Exception:
        return fallback


def _bar_interval_minutes(timeframe: str) -> int:
    normalized = str(timeframe or "").strip().lower()
    digits = "".join(ch for ch in normalized if ch.isdigit())
    value = int(digits) if digits else 1
    if "hour" in normalized:
        return value * 60
    return value


def _bar_fetch_limit(config: IndexReactionConfig) -> int:
    interval_minutes = max(_bar_interval_minutes(config.bar_timeframe), 1)
    lookback_bars = ceil(config.bar_lookback_minutes / interval_minutes)
    volume_bars = config.volume_lookback_bars + config.confirmation_bars
    return max(lookback_bars + 2, volume_bars, 10)


def _snapshot_path(config: IndexReactionConfig, trading_day: date) -> Path:
    return _snapshot_dir(config) / f"session_snapshot_{trading_day.strftime('%Y%m%d')}.json"


def _range_trend_regime_reason_codes(
    regime: RangeTrendRegimeSnapshot,
    *,
    block_reason: str | None = None,
) -> list[str]:
    reasons = [
        f"session_regime={regime.regime}",
        f"ma_slope={regime.ma_slope:+.4f}",
        f"atr_ratio={regime.atr_ratio:.2f}",
        f"support_touches={regime.support_touches}",
        f"resistance_touches={regime.resistance_touches}",
    ]
    if block_reason:
        reasons.append(block_reason)
    return reasons


def _corridor_breakout_confirm(
    bars: list[Any],
    *,
    confirmation_bars: int,
    reference_level: float,
    direction: str,
) -> bool:
    if len(bars) < confirmation_bars:
        return False
    ordered = sorted(
        (bar for bar in bars if getattr(bar, "timestamp", None) is not None),
        key=lambda bar: bar.timestamp,
    )
    if len(ordered) < confirmation_bars:
        return False
    recent = ordered[-confirmation_bars:]
    closes = [float(getattr(bar, "close", 0.0) or 0.0) for bar in recent]
    if direction == "up":
        return all(close > reference_level for close in closes) and closes == sorted(closes)
    return all(close < reference_level for close in closes) and closes == sorted(
        closes,
        reverse=True,
    )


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


def _high_conviction_alignment_block_reason(
    *,
    enabled: bool,
    morning_direction: str,
    morning_confidence: str,
    live_bias: str,
    put_share: float,
    call_share: float,
    aligned_share_floor: float,
) -> str | None:
    """Block balanced corridors on high-conviction directional mornings.

    A 50/50 corridor on a strongly directional morning ignores the thesis.
    Symmetric to the existing call/put heavy opposed checks — reuses the same
    `aligned_share_floor` (typically 0.55, from
    `corridor_directional_max_opposing_side_credit_share`) as an aligned-side
    floor. Only fires when the morning artifact reports confidence=high; the
    live trend must not be actively opposing (e.g. bullish morning with a
    bearish live trend bypasses — the existing call/put-heavy checks already
    cover the bearish case there).
    """
    if not enabled:
        return None
    if morning_confidence != "high":
        return None
    if morning_direction == "bullish" and live_bias != "bearish":
        if put_share < aligned_share_floor:
            return "unaligned_corridor_against_high_conviction_bullish_bias"
    if morning_direction == "bearish" and live_bias != "bullish":
        if call_share < aligned_share_floor:
            return "unaligned_corridor_against_high_conviction_bearish_bias"
    return None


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
        self._candidate_selector = candidate_selector or select_top_option_candidates
        self._shared_flow_hydrator = (
            shared_flow_hydrator or whale_engine.hydrate_index_flow_artifact
        )
        # Per-engine timing engine: index_reaction holds corridors deeper into
        # the afternoon than the standalone 0DTE service does, so it gets its
        # own ZeroDTETimingEngine constructed from config-driven boundaries.
        # The shared zero_dte_timing_engine singleton is intentionally not
        # touched — services/zero_dte/* continues to use it unchanged.
        self._timing_engine = self._build_timing_engine()
        self._entered_symbols: set[str] = set()
        self._entered_trade_count = 0
        self._count_hydrated_for_day: bool = False
        self._state_trading_day: date | None = None
        self._completed_premarket_snapshot_slots: set[str] = set()
        self._completed_intraday_snapshot_slots: set[str] = set()
        self._last_intraday_alert_at: dict[str, datetime] = {}
        self._last_no_trade_signature: dict[str, tuple[str, ...]] = {}
        self._last_gamma_warning_signature: dict[str, str] = {}
        self._last_gamma_refresh_attempt_at: datetime | None = None
        self._last_corridor_plan_by_symbol: dict[str, IndexIronCorridorPlan] = {}
        self._last_corridor_candidate_by_symbol: dict[str, StrategyCandidate] = {}
        self._last_strike_warning_at: dict[str, datetime] = {}
        self._directional_reentry_cooldown_until: dict[str, datetime] = {}
        self._corridor_stop_handoff_by_symbol: dict[str, dict[str, Any]] = {}
        self._corridor_stopped_out_symbols: set[str] = set()
        # Pivot watcher state: per-symbol count of pivots already executed
        # this trading day. Caps at `direction_predictor_max_pivots_per_day`
        # to prevent ping-pong on a chopping tape.
        self._predictor_pivot_count_by_symbol: dict[str, int] = {}
        self._corridor_stop_lockout_file = _PROJECT_ROOT / "logs" / "corridor_stop_lockout.json"
        # In-memory running peak profit_capture per open trade. The persisted
        # current_pnl on zero_dte_positions only reflects the latest tick, so
        # the +50% trailing tier compares against the previous tick (1-tick
        # high). The early-runner tier needs a true session-high to trigger
        # reliably on multi-tick reversals — so we cache it here.
        self._corridor_peak_capture_by_trade_id: dict[str, float] = {}
        # Per-account kill switch — broker-driven, no DB persistence. The
        # index account is a separate Alpaca login from the equity-options
        # account managed by run_paper, so it needs its own daily-loss-cap
        # check. Re-querying the broker on every entry evaluation is cheap
        # (~1 HTTP call) and keeps the source of truth in the broker rather
        # than memoising state across processes via the database.
        self._kill_switch: KillSwitch = KillSwitch(
            broker=self._broker,
            persist=False,
            name="index_account",
        )
        self._vix_change_cache: float | None = None
        self._vix_change_cache_at: datetime | None = None

    def _build_timing_engine(self) -> ZeroDTETimingEngine:
        """Build a per-instance timing engine from config-driven boundaries.

        Per-field fallback: if a single timing override fails to parse, that
        field reverts to the shared singleton's default and we log which one.
        Keeps any other valid overrides intact instead of losing the entire
        per-engine policy on a single typo.

        Note: IndexReactionConfig has a model_validator that catches parse
        errors at config-load time, so under normal operation the per-field
        try/except never fires. It exists as defense-in-depth for attribute
        overrides that bypass the validator (frozen=False on the model).
        """
        defaults = zero_dte_timing_engine.policy

        def _parse(field_name: str, fallback: time) -> time:
            raw = getattr(self.config, field_name, None)
            try:
                return time.fromisoformat(str(raw))
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "[index_reaction] Invalid timing override %s=%r (%s) — using shared default %s",
                    field_name,
                    raw,
                    exc,
                    fallback.strftime("%H:%M"),
                )
                return fallback

        policy = ZeroDTETimingPolicy(
            opening_observation_start=defaults.opening_observation_start,
            primary_entry_start=defaults.primary_entry_start,
            primary_entry_end=defaults.primary_entry_end,
            secondary_entry_end=_parse("timing_secondary_entry_end", defaults.secondary_entry_end),
            management_end=_parse("timing_management_end", defaults.management_end),
            reduction_end=_parse("timing_reduction_end", defaults.reduction_end),
            force_flat_end=_parse("timing_force_flat_end", defaults.force_flat_end),
            allow_secondary_entries=defaults.allow_secondary_entries,
        )
        return ZeroDTETimingEngine(policy=policy)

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

    def _corridor_policy_for_symbol(self, symbol: str) -> IndexCorridorPolicy | None:
        normalized = str(symbol or "").strip().upper()
        # Minimum spot-to-short-strike buffer (points). Same-day-expiry corridors
        # are vulnerable to entries where both shorts hug spot — see CLAUDE.md
        # "Corridor minimum spot-to-short buffer" gotcha for the 2026-05-04 case.
        # Index-multiplier symbols (SPX/SPXW) need to scale up because the
        # underlying notional is 10x SPY.
        min_buffer = float(self.config.corridor_min_short_strike_buffer_points or 0.0)
        if normalized == "SPY":
            if str(settings.broker or "").strip().lower() == "alpaca":
                return IndexCorridorPolicy(
                    execution_symbol="SPY",
                    execution_price_multiplier=1.0,
                    same_day_only=True,
                    wing_width_points=5.0,  # wider wings → more liquid strikes, fewer unfilled legs
                    min_credit=0.25,  # raised from $0.15: enforce meaningful credit before risking 4-leg fill slippage
                    min_short_strike_buffer_points=min_buffer,
                )
            return IndexCorridorPolicy(
                execution_symbol="SPXW",
                execution_price_multiplier=10.0,
                same_day_only=True,
                min_short_strike_buffer_points=min_buffer * 10.0,
            )
        if normalized in {"SPX", "SPXW"}:
            return IndexCorridorPolicy(
                execution_symbol=normalized,
                execution_price_multiplier=1.0,
                same_day_only=True,
                min_short_strike_buffer_points=min_buffer * 10.0,
            )
        return None

    def _directional_spread_policy_for_symbol(
        self, symbol: str
    ) -> IndexDirectionalSpreadPolicy | None:
        """Build the per-symbol directional credit-spread policy.

        Returns None for symbols the index_reaction engine doesn't trade.
        SPX/SPXW scale the wing-width by the index multiplier (10x SPY).
        """
        normalized = str(symbol or "").strip().upper()
        if normalized == "SPY":
            if str(settings.broker or "").strip().lower() == "alpaca":
                return IndexDirectionalSpreadPolicy(
                    execution_symbol="SPY",
                    execution_price_multiplier=1.0,
                    same_day_only=True,
                    wing_width_points=float(self.config.directional_spread_wing_width_points),
                    min_credit=float(self.config.directional_spread_min_credit),
                    min_credit_width_ratio=float(
                        self.config.directional_spread_min_credit_width_ratio
                    ),
                    short_strike_buffer_pct=float(
                        self.config.directional_spread_short_strike_buffer_pct
                    ),
                    short_strike_max_distance_pct=float(
                        self.config.directional_spread_short_strike_max_distance_pct
                    ),
                )
            return IndexDirectionalSpreadPolicy(
                execution_symbol="SPXW",
                execution_price_multiplier=10.0,
                same_day_only=True,
                wing_width_points=float(self.config.directional_spread_wing_width_points) * 10.0,
                min_credit=float(self.config.directional_spread_min_credit),
                min_credit_width_ratio=float(self.config.directional_spread_min_credit_width_ratio),
                short_strike_buffer_pct=float(
                    self.config.directional_spread_short_strike_buffer_pct
                ),
                short_strike_max_distance_pct=float(
                    self.config.directional_spread_short_strike_max_distance_pct
                ),
            )
        if normalized in {"SPX", "SPXW"}:
            return IndexDirectionalSpreadPolicy(
                execution_symbol=normalized,
                execution_price_multiplier=1.0,
                same_day_only=True,
                wing_width_points=float(self.config.directional_spread_wing_width_points) * 10.0,
                min_credit=float(self.config.directional_spread_min_credit),
                min_credit_width_ratio=float(self.config.directional_spread_min_credit_width_ratio),
                short_strike_buffer_pct=float(
                    self.config.directional_spread_short_strike_buffer_pct
                ),
                short_strike_max_distance_pct=float(
                    self.config.directional_spread_short_strike_max_distance_pct
                ),
            )
        return None

    def _build_direction_predictor_inputs(
        self,
        *,
        now_utc: datetime,
        bars: list[Any] | None,
        session_regime: RangeTrendRegimeSnapshot | None,
        gamma: GammaRegimeSnapshot | None,
        price: float,
    ) -> DirectionPredictorInputs:
        """Construct predictor inputs from the runtime's existing snapshots.

        Each signal is best-effort: when a particular input isn't available
        (e.g. flip level not detected, VIX feed down), we pass None and the
        predictor downweights that signal. Never fails — at minimum the
        predictor gets a `live_trend` from bars.
        """
        morning = self._load_morning_market_bias(now_utc)
        morning_direction = str(morning.get("direction") or "").strip().lower() or None
        morning_confidence = str(morning.get("confidence") or "").strip().lower() or None
        try:
            morning_score = (
                float(morning.get("score")) if morning.get("score") is not None else None
            )
        except (TypeError, ValueError):
            morning_score = None

        # Premarket gap: average of SPY/QQQ/IWM premarket change_pct, if recorded.
        premarket_gap_pct: float | None = None
        try:
            premarket = morning.get("premarket_etf") if isinstance(morning, dict) else None
            if isinstance(premarket, dict) and premarket:
                changes = []
                for symbol_data in premarket.values():
                    if isinstance(symbol_data, dict):
                        c = symbol_data.get("change_pct")
                        if c is not None:
                            # change_pct in artifact is in percent (e.g. 0.98), convert to fraction
                            changes.append(float(c) / 100.0)
                if changes:
                    premarket_gap_pct = sum(changes) / len(changes)
        except Exception:
            premarket_gap_pct = None

        live_trend = self._live_trend_bias(bars=bars, session_regime=session_regime)

        # Gamma context: signed distance from flip as fraction of price.
        gamma_distance_signed_pct: float | None = None
        if gamma is not None and price > 0:
            flip = getattr(gamma, "flip_level", None)
            if flip is not None and float(flip) > 0:
                gamma_distance_signed_pct = (price - float(flip)) / price

        vix_change_pct: float | None = self._vix_change_cache

        return DirectionPredictorInputs(
            morning_direction=morning_direction,
            morning_confidence=morning_confidence,
            morning_score=morning_score,
            premarket_gap_pct=premarket_gap_pct,
            live_trend=live_trend,
            gamma_distance_signed_pct=gamma_distance_signed_pct,
            vix_change_pct=vix_change_pct,
        )

    def _run_direction_predictor(
        self,
        *,
        now_utc: datetime,
        bars: list[Any] | None,
        session_regime: RangeTrendRegimeSnapshot | None,
        gamma: GammaRegimeSnapshot | None,
        price: float,
    ) -> tuple[PredictorDecision, DirectionPredictorInputs]:
        """Run the predictor with the configured neutral threshold."""
        inputs = self._build_direction_predictor_inputs(
            now_utc=now_utc,
            bars=bars,
            session_regime=session_regime,
            gamma=gamma,
            price=price,
        )
        decision = predict_direction(
            inputs,
            neutral_threshold=float(self.config.direction_predictor_neutral_threshold),
        )
        return decision, inputs

    def _should_route_to_directional_spread(
        self,
        now_utc: datetime,
        *,
        bars: list[Any] | None = None,
        session_regime: RangeTrendRegimeSnapshot | None = None,
        gamma: GammaRegimeSnapshot | None = None,
        price: float = 0.0,
        precomputed_decision: PredictorDecision | None = None,
    ) -> str | None:
        """Decide whether to route this entry to a directional credit spread.

        Returns "bull_put" / "bear_call" / None. None = stay on corridor path.

        Two paths:
          - When `direction_predictor_router_enabled` is True (default):
            uses the multi-signal predictor combining morning bias, premarket
            gap, live trend, gamma context, and VIX change.
          - Else: legacy path — raw morning_bias artifact (kept as a fallback
            for operators who want the simpler routing).

        `precomputed_decision`: when the caller has already run the predictor
        in the same cycle (e.g. for telemetry), pass it here so we don't
        rerun it. Avoids the inconsistency where caller's `try/except`
        around the predictor logs a fallback intent but the router then
        reruns the same call and may raise again under the new path.
        """
        if not bool(self.config.directional_spread_enabled):
            return None

        if bool(self.config.direction_predictor_router_enabled):
            if precomputed_decision is not None:
                decision = precomputed_decision
            else:
                decision, _ = self._run_direction_predictor(
                    now_utc=now_utc,
                    bars=bars,
                    session_regime=session_regime,
                    gamma=gamma,
                    price=price,
                )
            min_conf = float(self.config.direction_predictor_router_min_confidence)
            if decision.confidence < min_conf:
                return None
            if decision.direction == "bullish":
                return "bull_put"
            if decision.direction == "bearish":
                return "bear_call"
            return None

        # Legacy raw-morning-bias path
        morning = self._load_morning_market_bias(now_utc)
        direction = str(morning.get("direction") or "").strip().lower()
        if direction not in {"bullish", "bearish"}:
            return None
        confidence_rank = {"low": 1, "medium": 2, "high": 3}
        morning_conf = str(morning.get("confidence") or "").strip().lower()
        floor = str(self.config.directional_spread_min_confidence or "high").strip().lower()
        if confidence_rank.get(morning_conf, 0) < confidence_rank.get(floor, 3):
            return None
        return "bull_put" if direction == "bullish" else "bear_call"

    def _corridor_pretrade_block_reason(
        self,
        *,
        positioning: SessionPositioningSnapshot,
        plan: IndexIronCorridorPlan,
        bars: list[Any] | None = None,
        session_regime: RangeTrendRegimeSnapshot | None = None,
    ) -> str | None:
        if plan.confidence < float(self.config.corridor_min_confidence):
            return (
                f"corridor_confidence_below_min="
                f"{plan.confidence:.2f}<{float(self.config.corridor_min_confidence):.2f}"
            )
        if (
            bool(self.config.corridor_block_fallback_compression)
            and positioning.state == "compression"
            and int(positioning.actionable_flow_count or 0) <= 0
        ):
            return "fallback_compression_without_actionable_flow"
        if (
            bool(self.config.corridor_block_gamma_trend_neutral)
            and str(plan.gamma_regime or "").strip().lower() == "trend"
            and str(plan.directional_bias or "").strip().lower() == "neutral"
        ):
            return "gamma_trend_neutral_corridor_mismatch"
        bias = str(plan.directional_bias or "").strip().lower()
        if bias == "neutral" and bool(
            getattr(self.config, "corridor_block_neutral_when_trending", True)
        ):
            live_trend = self._live_trend_bias(bars=bars, session_regime=session_regime)
            if live_trend in ("bullish", "bearish"):
                return f"neutral_corridor_blocked_live_trend_{live_trend}"
        atr_floor_mult = float(getattr(self.config, "corridor_min_range_atr_multiplier", 0.6))
        if atr_floor_mult > 0 and bars and len(bars) >= 5:
            atr = self._compute_atr_from_bars(bars, period=min(14, len(bars)))
            if atr > 0:
                min_range = atr * atr_floor_mult
                plan_range = plan.upper_bound - plan.lower_bound
                if plan_range < min_range:
                    return f"projected_range_below_atr_floor=" f"{plan_range:.2f}<{min_range:.2f}"
        return None

    @staticmethod
    def _compute_atr_from_bars(bars: list[Any], period: int = 14) -> float:
        if not bars or len(bars) < 2:
            return 0.0
        trs: list[float] = []
        for i in range(1, len(bars)):
            hi = float(getattr(bars[i], "high", 0) or 0)
            lo = float(getattr(bars[i], "low", 0) or 0)
            prev_c = float(getattr(bars[i - 1], "close", 0) or 0)
            tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
            trs.append(tr)
        if not trs:
            return 0.0
        use = trs[-period:] if len(trs) >= period else trs
        return sum(use) / len(use)

    def _log_range_premium_evaluation(
        self,
        *,
        symbol: str,
        evaluation: RangePremiumEvaluation,
    ) -> None:
        if evaluation.qualified and evaluation.candidate is not None:
            short_put = next(
                (leg for leg in evaluation.candidate.legs if leg.leg_id == "short_put"),
                None,
            )
            short_call = next(
                (leg for leg in evaluation.candidate.legs if leg.leg_id == "short_call"),
                None,
            )
            logger.info(
                "[index_reaction] Range premium trade %s structure=%s range=%.2f-%.2f "
                "confidence=%.2f short_put=%.2f short_call=%.2f credit=%.2f width=%.2f "
                "paper_only=%s reasons=%s",
                symbol,
                evaluation.structure_type,
                float(evaluation.lower_bound or 0.0),
                float(evaluation.upper_bound or 0.0),
                evaluation.range_confidence,
                float(short_put.strike) if short_put is not None else 0.0,
                float(short_call.strike) if short_call is not None else 0.0,
                float(evaluation.candidate.entry_net_credit),
                float(evaluation.candidate.width_points),
                evaluation.paper_only,
                list(evaluation.reason_codes),
            )
            return
        logger.info(
            "[index_reaction] Range premium rejected %s range=%.2f-%.2f confidence=%.2f "
            "reason=%s reasons=%s",
            symbol,
            float(evaluation.lower_bound or 0.0),
            float(evaluation.upper_bound or 0.0),
            evaluation.range_confidence,
            evaluation.reject_reason or "no_trade",
            list(evaluation.reason_codes),
        )

    def _option_chain_quotes_from_snapshots(self, raw_chain: Any) -> list[OptionChainQuote]:
        if not isinstance(raw_chain, list):
            return []
        quotes: list[OptionChainQuote] = []
        for snap in raw_chain:
            contract = getattr(snap, "contract", None)
            if contract is None:
                continue
            expiry = getattr(contract, "expiry", None)
            right = str(getattr(contract, "right", "") or "").upper()
            if expiry is None or right not in {"C", "P", "CALL", "PUT"}:
                continue
            bid = getattr(snap, "bid", None)
            ask = getattr(snap, "ask", None)
            if bid is None or ask is None or ask <= 0 or ask < bid:
                continue
            quotes.append(
                OptionChainQuote(
                    option_symbol=str(getattr(contract, "contract_id", "") or "") or None,
                    right="CALL" if right in {"C", "CALL"} else "PUT",
                    strike=float(getattr(contract, "strike", 0.0) or 0.0),
                    expiry=expiry,
                    bid=float(bid),
                    ask=float(ask),
                    delta=(float(snap.delta) if getattr(snap, "delta", None) is not None else None),
                )
            )
        return quotes

    def _tracked_position_aliases(self, ticker: str) -> set[str]:
        normalized = str(ticker or "").strip().upper()
        if not normalized:
            return set()
        tracked = {symbol.upper() for symbol in self.symbols}
        aliases: set[str] = set()
        if normalized in tracked:
            aliases.add(normalized)
        if normalized in {"SPX", "SPXW"} and "SPY" in tracked:
            aliases.add("SPY")
        return aliases

    def _corridor_owner_symbols(
        self,
        *,
        source_symbol: str,
        execution_symbol: str,
    ) -> set[str]:
        owners = {str(source_symbol or "").strip().upper()}
        owners.update(self._tracked_position_aliases(execution_symbol))
        owners.discard("")
        return owners

    def _corridor_limit_price(self, leg: Any) -> float | None:
        raw_price = leg.bid if leg.action == "SELL" else leg.ask
        if raw_price is None or float(raw_price or 0.0) <= 0.0:
            raw_price = leg.mid
        if raw_price is None or float(raw_price or 0.0) <= 0.0:
            return None
        return round(float(raw_price), 2)

    def _corridor_side_credit_profile(self, candidate: StrategyCandidate) -> dict[str, Any]:
        # Directional credit spreads are 2-leg by construction; the bias_guard
        # caller short-circuits before this function for those, but if a
        # caller does pass one through, we surface it cleanly rather than
        # report "missing_corridor_legs".
        if is_directional_spread_strategy(getattr(candidate, "strategy", None)):
            return {"valid": False, "reason": "directional_spread_no_corridor_profile"}
        legs_by_id = {str(leg.leg_id or ""): leg for leg in candidate.legs}

        def spread_credit(short_id: str, long_id: str) -> float | None:
            short_price = self._corridor_limit_price(legs_by_id[short_id])
            long_price = self._corridor_limit_price(legs_by_id[long_id])
            if short_price is None or long_price is None:
                return None
            return round(max(short_price - long_price, 0.0), 4)

        required = {"short_put", "long_put", "short_call", "long_call"}
        if not required.issubset(legs_by_id):
            return {"valid": False, "reason": "missing_corridor_legs"}
        put_credit = spread_credit("short_put", "long_put")
        call_credit = spread_credit("short_call", "long_call")
        if put_credit is None or call_credit is None:
            return {"valid": False, "reason": "missing_corridor_limit_prices"}
        total_credit = round(put_credit + call_credit, 4)
        if total_credit <= 0.0:
            return {
                "valid": False,
                "reason": "non_positive_corridor_side_credit",
                "put_credit": put_credit,
                "call_credit": call_credit,
                "total_credit": total_credit,
            }
        return {
            "valid": True,
            "put_credit": put_credit,
            "call_credit": call_credit,
            "total_credit": total_credit,
            "put_share": round(put_credit / total_credit, 4),
            "call_share": round(call_credit / total_credit, 4),
        }

    def _load_morning_market_bias(self, now_utc: datetime) -> dict[str, Any]:
        path = Path(str(self.config.corridor_morning_bias_path or "")).expanduser()
        if not path.is_absolute():
            path = _PROJECT_ROOT / path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"direction": "neutral", "confidence": "missing", "source": "missing"}
        except Exception as exc:
            return {
                "direction": "neutral",
                "confidence": "invalid",
                "source": "invalid",
                "error": str(exc),
            }
        if not isinstance(payload, dict):
            return {
                "direction": "neutral",
                "confidence": "invalid",
                "source": "invalid",
                "error": f"unexpected JSON type: {type(payload).__name__}",
            }
        trading_day = market_clock.to_et(now_utc).date().isoformat()
        if str(payload.get("date") or "") != trading_day:
            return {
                "direction": "neutral",
                "confidence": "stale",
                "source": "stale",
                "artifact_date": payload.get("date"),
            }
        direction = str(payload.get("direction") or "neutral").strip().lower()
        if direction not in {"bullish", "bearish", "neutral"}:
            direction = "neutral"
        try:
            score = float(payload.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        premarket_etf = payload.get("premarket_etf")
        if not isinstance(premarket_etf, dict):
            premarket_etf = None
        return {
            "direction": direction,
            "confidence": str(payload.get("confidence") or "low").strip().lower(),
            "score": score,
            "uw_actionable": bool(payload.get("uw_actionable", False)),
            "source": "artifact",
            "generated_at": payload.get("generated_at"),
            "premarket_etf": premarket_etf,
        }

    def _live_trend_bias(
        self,
        *,
        bars: list[Any] | None,
        session_regime: RangeTrendRegimeSnapshot | None,
    ) -> str:
        if not bool(self.config.corridor_live_trend_guard_enabled):
            return "neutral"
        if not bars or len(bars) < 3:
            return "neutral"
        try:
            first_close = float(bars[0].close)
            last_close = float(bars[-1].close)
        except Exception:
            return "neutral"
        if first_close <= 0.0:
            return "neutral"
        move_pct = (last_close - first_close) / first_close
        regime = str(getattr(session_regime, "regime", "") or "").lower()
        threshold = 0.001 if regime == "trend" else 0.002
        if move_pct >= threshold:
            return "bullish"
        if move_pct <= -threshold:
            return "bearish"
        return "neutral"

    _VIX_PROXY_SYMBOL = "VIXY"
    _VIX_CACHE_TTL_SEC = 120

    async def _refresh_vix_change(self, now_utc: datetime) -> None:
        if (
            self._vix_change_cache_at is not None
            and (now_utc - self._vix_change_cache_at).total_seconds() < self._VIX_CACHE_TTL_SEC
        ):
            return
        try:
            et = market_clock.to_et(now_utc)
            today_open = et.replace(hour=9, minute=30, second=0, microsecond=0)
            start_utc = today_open.astimezone(UTC)
            bars = await self._broker.get_bars(
                self._VIX_PROXY_SYMBOL,
                "5Min",
                start_utc,
                now_utc,
                limit=100,
            )
            if bars and len(bars) >= 2:
                open_close = float(bars[0].close)
                latest_close = float(bars[-1].close)
                if open_close > 0:
                    self._vix_change_cache = (latest_close - open_close) / open_close
                    self._vix_change_cache_at = now_utc
        except Exception as exc:
            logger.debug("[index_reaction] VIX proxy fetch failed: %s", exc)

    def _corridor_bias_guard_reason(
        self,
        *,
        source_symbol: str,
        candidate: StrategyCandidate,
        positioning: SessionPositioningSnapshot | None,
        bars: list[Any] | None,
        session_regime: RangeTrendRegimeSnapshot | None,
        now_utc: datetime,
    ) -> tuple[str | None, dict[str, Any]]:
        # Directional credit spreads are by construction aligned with the
        # morning thesis (we routed to them BECAUSE morning was high-conviction
        # directional). The corridor bias_guard logic — which evaluates
        # put_share/call_share balance — is structurally inapplicable to a
        # 2-leg single-side spread. Skip the gate entirely.
        if is_directional_spread_strategy(getattr(candidate, "strategy", None)):
            return None, {
                "engine": "index_reaction",
                "source_symbol": source_symbol,
                "execution_symbol": candidate.symbol,
                "skipped": "directional_spread_bypass_bias_guard",
                "morning_bias": self._load_morning_market_bias(now_utc),
            }
        profile = self._corridor_side_credit_profile(candidate)
        morning_bias = self._load_morning_market_bias(now_utc)
        live_bias = self._live_trend_bias(bars=bars, session_regime=session_regime)
        actionable_flow_count = (
            int(positioning.actionable_flow_count or 0) if positioning is not None else 0
        )
        uw_actionable = bool(morning_bias.get("uw_actionable")) or actionable_flow_count > 0
        metadata = {
            "engine": "index_reaction",
            "source_symbol": source_symbol,
            "execution_symbol": candidate.symbol,
            "side_credit_profile": profile,
            "morning_bias": morning_bias,
            "live_trend_bias": live_bias,
            "actionable_flow_count": actionable_flow_count,
            "uw_actionable": uw_actionable,
        }
        if not bool(self.config.corridor_bias_guard_enabled):
            return None, metadata
        if not bool(profile.get("valid")):
            return str(profile.get("reason") or "invalid_corridor_side_credit"), metadata

        call_share = float(profile["call_share"])
        put_share = float(profile["put_share"])
        max_opposing = float(self.config.corridor_directional_max_opposing_side_credit_share)
        morning_direction = str(morning_bias.get("direction") or "neutral").strip().lower()
        morning_confidence = str(morning_bias.get("confidence") or "").strip().lower()
        active_biases = {
            bias for bias in {morning_direction, live_bias} if bias in {"bullish", "bearish"}
        }
        if "bullish" in active_biases and call_share > max_opposing:
            return "call_heavy_corridor_against_bullish_bias", metadata
        if "bearish" in active_biases and put_share > max_opposing:
            return "put_heavy_corridor_against_bearish_bias", metadata

        high_conv_reason = _high_conviction_alignment_block_reason(
            enabled=bool(self.config.corridor_block_unaligned_high_conviction_directional),
            morning_direction=morning_direction,
            morning_confidence=morning_confidence,
            live_bias=live_bias,
            put_share=put_share,
            call_share=call_share,
            aligned_share_floor=max_opposing,
        )
        if high_conv_reason is not None:
            return high_conv_reason, metadata

        min_share = (
            float(self.config.corridor_neutral_min_side_credit_share)
            if uw_actionable
            else float(self.config.corridor_no_uw_min_side_credit_share)
        )
        if not active_biases and min(put_share, call_share) < min_share:
            return "unbalanced_neutral_corridor_side_credit", metadata
        return None, metadata

    async def _persist_corridor_candidate(
        self,
        *,
        source_symbol: str,
        candidate: StrategyCandidate,
        plan: IndexIronCorridorPlan,
        gamma: GammaRegimeSnapshot | None,
        price: float,
    ) -> None:
        metadata = {
            "engine": "index_reaction",
            "source_symbol": source_symbol,
            "execution_symbol": candidate.symbol,
            "projected_range": {
                "lower_bound": plan.lower_bound,
                "upper_bound": plan.upper_bound,
                "midpoint": plan.midpoint,
                "directional_bias": plan.directional_bias,
                "confidence": plan.confidence,
            },
            "gamma_regime": gamma.regime if gamma is not None else "unavailable",
            "underlying_price": round(float(price or 0.0), 2),
        }
        try:
            await zero_dte_persistence.save_candidate(
                candidate=candidate,
                metadata=metadata,
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Unable to persist corridor candidate %s: %s",
                candidate.trade_id,
                exc,
            )

    async def _persist_corridor_risk(
        self,
        *,
        candidate: StrategyCandidate,
        approved: bool,
        position_size: int,
        risk_budget_used_pct: float,
        reason_codes: list[str],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            await zero_dte_persistence.save_risk_decision(
                candidate_id=candidate.candidate_id,
                decision=RiskDecision(
                    approved=approved,
                    position_size=position_size,
                    risk_budget_used_pct=risk_budget_used_pct,
                    risk_reason_codes=reason_codes,
                ),
                trade_id=candidate.trade_id,
                scope="candidate",
                metadata=metadata or {"engine": "index_reaction"},
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Unable to persist corridor risk decision %s: %s",
                candidate.trade_id,
                exc,
            )

    async def _rollback_corridor_legs(
        self,
        *,
        candidate: StrategyCandidate,
        contracts: int,
        placed_legs: list[Any],
    ) -> None:
        for leg in reversed(placed_legs):
            close_side = "buy" if leg.action == "SELL" else "sell"
            option_symbol = self._corridor_option_symbol(
                symbol=candidate.symbol,
                right=leg.right,
                expiry=leg.expiry,
                strike=leg.strike,
            )
            quantity = max(int(contracts * leg.quantity), 1)
            attempts_remaining = 2
            while attempts_remaining > 0:
                try:
                    await self._broker.place_option_order(
                        symbol=candidate.symbol,
                        right=leg.right,
                        expiry=leg.expiry,
                        strike=leg.strike,
                        qty=quantity,
                        side=close_side,
                        order_type="market",
                        limit_price=None,
                        position_intent="buy_to_close" if close_side == "buy" else "sell_to_close",
                    )
                    logger.warning(
                        "[index_reaction] Corridor rollback %s %s %.0f qty=%s",
                        candidate.symbol,
                        leg.right,
                        leg.strike,
                        quantity,
                    )
                    break
                except httpx.HTTPStatusError as http_exc:
                    attempts_remaining -= 1
                    if (
                        http_exc.response.status_code == 422
                        and "position intent" in http_exc.response.text.lower()
                        and attempts_remaining > 0
                    ):
                        logger.warning(
                            "[index_reaction] Corridor rollback waiting %s %s %.0f qty=%s "
                            "for broker settlement before retry",
                            candidate.symbol,
                            leg.right,
                            leg.strike,
                            quantity,
                        )
                        if await self._wait_for_corridor_leg_closeable(option_symbol):
                            continue
                    logger.error(
                        "[index_reaction] Corridor rollback failed %s %s %.0f: %s",
                        candidate.symbol,
                        leg.right,
                        leg.strike,
                        http_exc,
                    )
                    break
                except Exception as exc:
                    logger.error(
                        "[index_reaction] Corridor rollback failed %s %s %.0f: %s",
                        candidate.symbol,
                        leg.right,
                        leg.strike,
                        exc,
                    )
                    break

    async def _place_corridor_legs(
        self,
        *,
        source_symbol: str,
        candidate: StrategyCandidate,
        contracts: int,
    ) -> tuple[float, list[dict]] | None:
        # Submit all 4 legs as a single atomic mleg order so Alpaca applies
        # defined-risk spread margin instead of full cash-secured-put collateral.
        quantity = max(contracts, 1)
        net_credit = candidate.entry_net_credit  # per-share credit for the condor
        # Use market order in paper mode (limit orders on short options rarely fill
        # at mid in paper; this matches pre-existing single-leg paper behaviour).
        is_alpaca_paper = str(settings.broker or "").strip().lower() == "alpaca" and bool(
            getattr(settings, "is_paper", False)
        )
        net_limit_price = (
            None if is_alpaca_paper else (round(net_credit, 2) if net_credit > 0 else None)
        )

        leg_dicts = [
            {
                "right": leg.right,
                "expiry": leg.expiry,
                "strike": leg.strike,
                "side": "sell" if leg.action == "SELL" else "buy",
                "position_intent": "sell_to_open" if leg.action == "SELL" else "buy_to_open",
            }
            for leg in candidate.legs
        ]

        try:
            order = await self._broker.place_multi_leg_option_order(
                underlying=candidate.symbol,
                legs=leg_dicts,
                qty=quantity,
                net_limit_price=net_limit_price,
            )
        except Exception as exc:
            logger.error(
                "[index_reaction] Corridor mleg order failed source=%s exec=%s qty=%s: %s",
                source_symbol,
                candidate.symbol,
                quantity,
                exc,
            )
            return None

        fill_credit = float(getattr(order, "filled_avg_price", 0.0) or net_credit or 0.0)
        total_credit = fill_credit * 100.0 * quantity
        if total_credit <= 0.0:
            total_credit = net_credit * 100.0 * quantity

        placed_leg_records: list[dict] = [
            {
                "leg_id": leg.leg_id,
                "action": leg.action,
                "right_type": leg.right,
                "strike": leg.strike,
                "expiry": leg.expiry,
                "quantity": quantity,
                "entry_price": round(self._corridor_limit_price(leg) or leg.mid or 0.0, 4),
            }
            for leg in candidate.legs
        ]

        logger.info(
            "[index_reaction] Corridor mleg placed source=%s exec=%s qty=%s net_credit=%.4f "
            "status=%s order=%s",
            source_symbol,
            candidate.symbol,
            quantity,
            fill_credit,
            getattr(order, "status", ""),
            getattr(order, "order_id", ""),
        )

        return round(total_credit, 2), placed_leg_records

    async def _execute_iron_corridor_candidate(
        self,
        *,
        source_symbol: str,
        candidate: StrategyCandidate,
        plan: IndexIronCorridorPlan,
        gamma: GammaRegimeSnapshot | None,
        price: float,
        now_utc: datetime,
        dry_run: bool | None = None,
        positioning: SessionPositioningSnapshot | None = None,
        bars: list[Any] | None = None,
        session_regime: RangeTrendRegimeSnapshot | None = None,
    ) -> bool:
        is_dry_run = self.config.dry_run if dry_run is None else dry_run
        owner_symbols = self._corridor_owner_symbols(
            source_symbol=source_symbol,
            execution_symbol=candidate.symbol,
        )
        # Defense-in-depth: even if the candidate-evaluation pass started before
        # the force-flat window, refuse to place the entry once we cross it.
        # See comment in _is_entry_window for context.
        if self._timing_engine.should_force_flat(now_utc):
            logger.info(
                "[index_reaction] Corridor blocked %s force_flat_window_active",
                source_symbol,
            )
            return True
        if self._entered_trade_count >= self.config.max_trades_per_day:
            logger.info(
                "[index_reaction] Corridor blocked %s max_trades_per_day_reached",
                source_symbol,
            )
            return True
        # Same-day re-entry block on the SAME source symbol. Mirrors PR #30
        # for the equity scan. Today (2026-04-30) the bot took a SPY corridor
        # at 08:45 → +$1,876, then immediately fired a second SPY corridor at
        # 11:53 (4 min after first close) at half the credit → -$1,200. The
        # second entry was structurally worse (less premium per unit risk)
        # and confidence didn't reflect that. _entered_symbols is hydrated
        # from DB at start of day so this survives runtime restarts.
        already_entered = owner_symbols & self._entered_symbols
        if already_entered:
            logger.info(
                "[index_reaction] Corridor blocked %s already_traded_today owners=%s",
                source_symbol,
                sorted(already_entered),
            )
            return True
        # Credit floor gate.
        # Corridors use corridor_min_entry_net_credit ($0.40 default).
        # Directional spreads use directional_spread_min_credit ($0.25 default)
        # enforced by the spread builder, PLUS a defensive backstop here so a
        # future loosening of the builder's threshold can't sneak sub-$0.20
        # trades through the pipeline.
        _DIRECTIONAL_SPREAD_DEFENSIVE_FLOOR = 0.20
        if is_directional_spread_strategy(getattr(candidate, "strategy", None)):
            if candidate.entry_net_credit < _DIRECTIONAL_SPREAD_DEFENSIVE_FLOOR:
                logger.info(
                    "[index_reaction] Directional spread blocked %s credit=%.4f below defensive floor=%.2f",
                    source_symbol,
                    candidate.entry_net_credit,
                    _DIRECTIONAL_SPREAD_DEFENSIVE_FLOOR,
                )
                return True
        else:
            min_credit = self.config.corridor_min_entry_net_credit
            if min_credit > 0.0 and candidate.entry_net_credit < min_credit:
                logger.info(
                    "[index_reaction] Corridor blocked %s thin_net_credit=%.4f min=%.4f",
                    source_symbol,
                    candidate.entry_net_credit,
                    min_credit,
                )
                return True
        broker_open_symbols = await self._open_position_underlyings()
        open_owner_symbols = owner_symbols & broker_open_symbols
        if open_owner_symbols:
            logger.info(
                "[index_reaction] Corridor blocked %s open_broker_position owners=%s",
                source_symbol,
                sorted(open_owner_symbols),
            )
            return True

        await self._persist_corridor_candidate(
            source_symbol=source_symbol,
            candidate=candidate,
            plan=plan,
            gamma=gamma,
            price=price,
        )

        bias_block_reason, bias_metadata = self._corridor_bias_guard_reason(
            source_symbol=source_symbol,
            candidate=candidate,
            positioning=positioning,
            bars=bars,
            session_regime=session_regime,
            now_utc=now_utc,
        )
        logger.info(
            "[index_reaction] Corridor bias guard %s exec=%s reason=%s profile=%s morning=%s live=%s",
            source_symbol,
            candidate.symbol,
            bias_block_reason or "pass",
            bias_metadata.get("side_credit_profile"),
            bias_metadata.get("morning_bias"),
            bias_metadata.get("live_trend_bias"),
        )
        if bias_block_reason is not None:
            await self._persist_corridor_risk(
                candidate=candidate,
                approved=False,
                position_size=0,
                risk_budget_used_pct=0.0,
                reason_codes=[bias_block_reason],
                metadata=bias_metadata,
            )
            return True

        policy = resolve_options_policy(settings_obj=settings)
        now_et = market_clock.to_et(now_utc)
        mode_multiplier = self.config.after_2pm_size_mult if now_et.hour >= 14 else 1.0
        per_contract_risk = max(float(candidate.max_loss or 0.0), 0.01)
        account_equity = 0.0
        get_account = getattr(self._broker, "get_account", None)
        if callable(get_account):
            try:
                account = await get_account()
                account_equity = float(getattr(account, "equity", 0.0) or 0.0)
            except Exception as exc:
                if not is_dry_run:
                    logger.error(
                        "[index_reaction] Corridor account lookup failed %s exec=%s: %s",
                        source_symbol,
                        candidate.symbol,
                        exc,
                    )
                    return True
        # Use the per-engine index_reaction override when set, otherwise fall
        # back to the global per-trade risk budget. Lets the corridor strategy
        # run hotter than the equity options scan without scaling both together.
        engine_max_risk_pct = float(getattr(self.config, "max_risk_per_trade_pct", 0.0) or 0.0)
        risk_per_trade_pct = (
            engine_max_risk_pct
            if engine_max_risk_pct > 0.0
            else float(policy.max_risk_per_trade_pct)
        )
        risk_budget = max(
            account_equity
            * risk_per_trade_pct
            * float(policy.position_size_multiplier)
            * float(mode_multiplier),
            0.0,
        )
        contracts = int(risk_budget // per_contract_risk) if risk_budget > 0.0 else 0
        max_contracts = int(self.config.max_contracts_per_corridor)
        contracts = min(contracts, max_contracts) if contracts > 0 else contracts
        budget_used_pct = round(
            ((contracts * per_contract_risk) / max(account_equity, 1.0)) * 100.0,
            4,
        )
        if is_dry_run and contracts <= 0:
            contracts = 1
            budget_used_pct = 0.0
        if contracts <= 0:
            await self._persist_corridor_risk(
                candidate=candidate,
                approved=False,
                position_size=0,
                risk_budget_used_pct=0.0,
                reason_codes=["corridor_risk_budget_too_small"],
                metadata={
                    "engine": "index_reaction",
                    "source_symbol": source_symbol,
                    "execution_symbol": candidate.symbol,
                    "risk_budget": risk_budget,
                    "candidate_max_loss": per_contract_risk,
                },
            )
            logger.info(
                "[index_reaction] Corridor size blocked %s exec=%s equity=%.2f risk_budget=%.2f max_loss=%.2f",
                source_symbol,
                candidate.symbol,
                account_equity,
                risk_budget,
                per_contract_risk,
            )
            return True

        await self._persist_corridor_risk(
            candidate=candidate,
            approved=True,
            position_size=contracts,
            risk_budget_used_pct=budget_used_pct,
            reason_codes=["corridor_risk_approved"],
            metadata={
                "engine": "index_reaction",
                "source_symbol": source_symbol,
                "execution_symbol": candidate.symbol,
                "risk_budget": risk_budget,
                "candidate_max_loss": per_contract_risk,
            },
        )

        if is_dry_run:
            self._entered_symbols.update(owner_symbols)
            self._entered_trade_count += 1
            logger.info(
                "[index_reaction] DRY RUN corridor entry source=%s exec=%s qty=%s credit=%.2f max_loss=%.2f owners=%s",
                source_symbol,
                candidate.symbol,
                contracts,
                candidate.entry_net_credit,
                candidate.max_loss,
                sorted(owner_symbols),
            )
            return True

        place_result = await self._place_corridor_legs(
            source_symbol=source_symbol,
            candidate=candidate,
            contracts=contracts,
        )
        if place_result is None:
            logger.error(
                "[index_reaction] Corridor execution failed source=%s exec=%s",
                source_symbol,
                candidate.symbol,
            )
            return True

        filled_credit, placed_leg_records = place_result
        try:
            # Save position first (satisfies FK), then legs immediately after.
            # Both writes are in the same try block so a failure in either is
            # caught and logged.  The monitoring loop runs on a ~2-minute cycle,
            # so the sub-millisecond gap between the two awaits is not a race.
            await zero_dte_persistence.save_position_open(
                candidate=candidate,
                filled_credit=filled_credit,
                opened_at=now_utc,
            )
            await zero_dte_persistence.save_position_legs(
                trade_id=candidate.trade_id,
                legs=placed_leg_records,
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Unable to persist opened corridor %s: %s",
                candidate.trade_id,
                exc,
            )

        self._entered_symbols.update(owner_symbols)
        self._entered_trade_count += 1
        logger.info(
            "[index_reaction] Corridor position opened source=%s exec=%s qty=%s filled_credit=%.2f owners=%s",
            source_symbol,
            candidate.symbol,
            contracts,
            filled_credit,
            sorted(owner_symbols),
        )
        short_put = next((leg.strike for leg in candidate.legs if leg.leg_id == "short_put"), None)
        long_put = next((leg.strike for leg in candidate.legs if leg.leg_id == "long_put"), None)
        short_call = next(
            (leg.strike for leg in candidate.legs if leg.leg_id == "short_call"), None
        )
        long_call = next((leg.strike for leg in candidate.legs if leg.leg_id == "long_call"), None)
        total_credit = round(filled_credit * contracts, 2)
        max_loss = round((candidate.width_points * contracts * 100) - total_credit, 2)
        asyncio.create_task(
            _tg(
                f"INDEX CORRIDOR OPENED\n"
                f"Symbol: {candidate.symbol}  Qty: {contracts}\n"
                f"Range: {short_put} / {short_call}  (wings: {long_put} / {long_call})\n"
                f"Credit: ${filled_credit:.2f}/contract  Total: ${total_credit:.0f}\n"
                f"Max loss: ${max_loss:.0f}  Width: {candidate.width_points:.0f}pts\n"
                f"Confidence: {getattr(self, '_last_confidence', 'n/a')}"
            )
        )
        return True

    def _is_index_reaction_corridor_candidate_data(
        self, candidate_data: dict[str, Any] | None
    ) -> bool:
        if not isinstance(candidate_data, dict):
            return False
        candidate_row = candidate_data.get("candidate")
        if not isinstance(candidate_row, dict):
            return False
        metadata = candidate_row.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        return str(metadata.get("engine") or "").strip().lower() == "index_reaction"

    def _candidate_trade_source_symbol(
        self,
        candidate_data: dict[str, Any] | None,
        *,
        fallback_symbol: str,
    ) -> str:
        candidate_row = (
            candidate_data.get("candidate") if isinstance(candidate_data, dict) else None
        )
        metadata = candidate_row.get("metadata") if isinstance(candidate_row, dict) else None
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        if isinstance(metadata, dict):
            source_symbol = str(metadata.get("source_symbol") or "").strip().upper()
            if source_symbol:
                return source_symbol
        return str(fallback_symbol or "").strip().upper()

    def _candidate_metadata_dict(self, candidate_data: dict[str, Any] | None) -> dict[str, Any]:
        candidate_row = (
            candidate_data.get("candidate") if isinstance(candidate_data, dict) else None
        )
        metadata = candidate_row.get("metadata") if isinstance(candidate_row, dict) else None
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        return metadata if isinstance(metadata, dict) else {}

    def _candidate_projected_range(
        self,
        candidate_data: dict[str, Any] | None,
    ) -> tuple[float, float] | None:
        metadata = self._candidate_metadata_dict(candidate_data)
        projected_range = metadata.get("projected_range")
        if not isinstance(projected_range, dict):
            return None
        try:
            lower_bound = float(projected_range.get("lower_bound") or 0.0)
            upper_bound = float(projected_range.get("upper_bound") or 0.0)
        except (TypeError, ValueError):
            return None
        if lower_bound <= 0.0 or upper_bound <= 0.0 or lower_bound >= upper_bound:
            return None
        return lower_bound, upper_bound

    def _directional_reentry_cooldown_minutes(self) -> int:
        interval_minutes = max(_bar_interval_minutes(self.config.bar_timeframe), 1)
        return max(interval_minutes * max(int(self.config.confirmation_bars), 1), 5)

    def _register_directional_reentry_cooldown(
        self,
        *,
        symbols: set[str],
        now_utc: datetime,
    ) -> None:
        cooldown_until = now_utc + timedelta(minutes=self._directional_reentry_cooldown_minutes())
        for symbol in symbols:
            normalized = str(symbol or "").strip().upper()
            if normalized:
                self._directional_reentry_cooldown_until[normalized] = cooldown_until

    def _symbols_in_directional_reentry_cooldown(self, now_utc: datetime) -> set[str]:
        expired = [
            symbol
            for symbol, cooldown_until in self._directional_reentry_cooldown_until.items()
            if cooldown_until <= now_utc
        ]
        for symbol in expired:
            self._directional_reentry_cooldown_until.pop(symbol, None)
        return set(self._directional_reentry_cooldown_until.keys())

    def _directional_reentry_cooldown_reason(
        self,
        *,
        symbol: str,
        now_utc: datetime,
    ) -> str | None:
        normalized = str(symbol or "").strip().upper()
        cooldown_until = self._directional_reentry_cooldown_until.get(normalized)
        if cooldown_until is None or cooldown_until <= now_utc:
            return None
        remaining_minutes = max((cooldown_until - now_utc).total_seconds() / 60.0, 0.0)
        return f"post_corridor_cooldown={remaining_minutes:.1f}m"

    def _corridor_leg_strikes(
        self,
        candidate_data: dict[str, Any] | None,
    ) -> tuple[float | None, float | None]:
        legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
        short_put: float | None = None
        short_call: float | None = None
        for leg in legs if isinstance(legs, list) else []:
            leg_id = str(leg.get("leg_id") or "").strip().lower()
            try:
                strike = float(leg.get("strike") or 0.0)
            except (TypeError, ValueError):
                continue
            if strike <= 0.0:
                continue
            if leg_id == "short_put":
                short_put = strike
            elif leg_id == "short_call":
                short_call = strike
        return short_put, short_call

    def _corridor_profit_target_pct(self) -> float:
        return float(getattr(self.config, "corridor_profit_target_pct", CORRIDOR_PROFIT_TARGET_PCT))

    def _corridor_runner_activation_pct(self) -> float:
        return float(
            getattr(
                self.config,
                "corridor_profit_runner_activation_pct",
                CORRIDOR_PROFIT_TARGET_PCT,
            )
        )

    def _corridor_runner_trailing_floor_pct(self) -> float:
        activation = self._corridor_runner_activation_pct()
        configured = float(
            getattr(self.config, "corridor_profit_runner_trailing_floor_pct", activation)
        )
        return min(configured, activation)

    def _corridor_runner_latest_hold_time(self) -> time:
        return _parse_time(
            str(getattr(self.config, "corridor_profit_runner_latest_hold_time", "14:15")),
            fallback=time(14, 15),
        )

    def _corridor_early_runner_activation_pct(self) -> float:
        return float(getattr(self.config, "corridor_early_runner_activation_pct", 0.10))

    def _corridor_early_runner_giveback_pct(self) -> float:
        return float(getattr(self.config, "corridor_early_runner_giveback_pct", 0.05))

    def _record_corridor_peak_capture(self, *, trade_id: str, profit_capture: float) -> float:
        if not trade_id:
            return profit_capture
        prior_peak = self._corridor_peak_capture_by_trade_id.get(trade_id)
        if prior_peak is None or profit_capture > prior_peak:
            self._corridor_peak_capture_by_trade_id[trade_id] = profit_capture
            return profit_capture
        return prior_peak

    def _release_corridor_peak_capture(self, trade_id: str) -> None:
        if trade_id:
            self._corridor_peak_capture_by_trade_id.pop(trade_id, None)

    def _corridor_previous_profit_capture(
        self,
        *,
        position_row: dict[str, Any],
        entry_credit: float,
    ) -> float | None:
        if entry_credit <= 0.0:
            return None
        try:
            current_pnl = position_row.get("current_pnl")
            if current_pnl is None:
                return None
            return float(current_pnl) / entry_credit
        except (TypeError, ValueError):
            return None

    async def _corridor_runner_hold_reason(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any],
        now_utc: datetime,
    ) -> tuple[bool, str]:
        if not bool(getattr(self.config, "corridor_profit_runner_enabled", False)):
            return False, "runner_disabled"

        latest_hold_time = self._corridor_runner_latest_hold_time()
        if now_utc.astimezone(ET).time() >= latest_hold_time:
            return False, f"runner_time_expired_{latest_hold_time.strftime('%H:%M')}"

        short_put, short_call = self._corridor_leg_strikes(candidate_data)
        if short_put is None or short_call is None:
            return False, "runner_missing_short_strikes"

        symbol = str(position_row.get("symbol") or "").strip().upper()
        if not symbol:
            return False, "runner_missing_symbol"
        try:
            bars = await self._fetch_recent_bars(symbol, now_utc)
        except Exception as exc:
            logger.debug(
                "[index_reaction] Corridor runner bar fetch failed trade=%s: %s",
                str(position_row.get("trade_id") or "")[:8],
                exc,
            )
            return False, "runner_bar_fetch_failed"
        if not bars:
            return False, "runner_missing_bars"

        latest_close = float(getattr(bars[-1], "close", 0.0) or 0.0)
        if latest_close <= 0.0:
            return False, "runner_invalid_price"

        distance_points = min(short_call - latest_close, latest_close - short_put)
        distance_pct = distance_points / latest_close
        min_distance_pct = float(
            getattr(self.config, "corridor_profit_runner_min_short_distance_pct", 0.0025)
        )
        if distance_points <= 0.0 or distance_pct < min_distance_pct:
            return (
                False,
                f"runner_short_distance_{distance_pct:.2%}<{min_distance_pct:.2%}",
            )
        return True, f"runner_hold_distance_{distance_pct:.2%}"

    def _corridor_stop_handoff_cooldown_minutes(self, symbol: str) -> int:
        normalized = str(symbol or "").strip().upper()
        if normalized == "SPY":
            return 2
        return self._directional_reentry_cooldown_minutes()

    def _register_corridor_stop_handoff(
        self,
        *,
        symbol: str,
        direction: str,
        reference_level: float,
        now_utc: datetime,
    ) -> None:
        normalized = str(symbol or "").strip().upper()
        if normalized != "SPY" or direction not in {"up", "down"} or reference_level <= 0.0:
            return
        self._corridor_stop_handoff_by_symbol[normalized] = {
            "direction": direction,
            "reference_level": float(reference_level),
            "eligible_after": now_utc
            + timedelta(minutes=self._corridor_stop_handoff_cooldown_minutes(normalized)),
            "expires_at": now_utc + timedelta(minutes=15),
        }

    def _active_corridor_stop_handoff(
        self,
        *,
        symbol: str,
        now_utc: datetime,
    ) -> dict[str, Any] | None:
        normalized = str(symbol or "").strip().upper()
        handoff = self._corridor_stop_handoff_by_symbol.get(normalized)
        if not isinstance(handoff, dict):
            return None
        expires_at = handoff.get("expires_at")
        if isinstance(expires_at, datetime) and expires_at <= now_utc:
            self._corridor_stop_handoff_by_symbol.pop(normalized, None)
            return None
        return handoff

    def _corridor_stop_handoff_cooldown_reason(
        self,
        *,
        symbol: str,
        now_utc: datetime,
    ) -> str | None:
        handoff = self._active_corridor_stop_handoff(symbol=symbol, now_utc=now_utc)
        if handoff is None:
            return None
        eligible_after = handoff.get("eligible_after")
        if not isinstance(eligible_after, datetime) or eligible_after <= now_utc:
            return None
        remaining_minutes = max((eligible_after - now_utc).total_seconds() / 60.0, 0.0)
        return f"post_corridor_handoff_cooldown={remaining_minutes:.1f}m"

    def _corridor_stop_handoff_ready(
        self,
        *,
        symbol: str,
        now_utc: datetime,
        bars: list[Any],
    ) -> dict[str, Any] | None:
        handoff = self._active_corridor_stop_handoff(symbol=symbol, now_utc=now_utc)
        if handoff is None:
            return None
        eligible_after = handoff.get("eligible_after")
        if not isinstance(eligible_after, datetime) or eligible_after > now_utc:
            return None
        direction = str(handoff.get("direction") or "").strip().lower()
        reference_level = float(handoff.get("reference_level") or 0.0)
        if direction not in {"up", "down"} or reference_level <= 0.0:
            return None
        if not _corridor_breakout_confirm(
            bars,
            confirmation_bars=max(int(self.config.confirmation_bars), 1),
            reference_level=reference_level,
            direction=direction,
        ):
            return None
        return handoff

    async def _maybe_register_corridor_stop_handoff(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any] | None,
        now_utc: datetime,
        exit_decision: ExitDecision,
    ) -> None:
        if exit_decision.action != ExitAction.STOP_OUT:
            return
        symbol = str(position_row.get("symbol") or "").strip().upper()
        if symbol != "SPY":
            return
        projected_range = self._candidate_projected_range(candidate_data)
        short_put, short_call = self._corridor_leg_strikes(candidate_data)
        if projected_range is None and short_put is None and short_call is None:
            return
        try:
            bars = await self._fetch_recent_bars(symbol, now_utc)
        except Exception:
            return
        if not bars:
            return
        latest_close = float(getattr(bars[-1], "close", 0.0) or 0.0)
        if latest_close <= 0.0:
            return
        lower_bound, upper_bound = projected_range if projected_range is not None else (0.0, 0.0)
        upside_level = max(
            upper_bound if upper_bound > 0.0 else 0.0,
            short_call if short_call is not None else 0.0,
        )
        downside_candidates = [
            level for level in (lower_bound, short_put) if level is not None and float(level) > 0.0
        ]
        downside_level = min(downside_candidates) if downside_candidates else None
        if upside_level > 0.0 and latest_close > upside_level:
            self._register_corridor_stop_handoff(
                symbol=symbol,
                direction="up",
                reference_level=upside_level,
                now_utc=now_utc,
            )
        elif downside_level is not None and latest_close < downside_level:
            self._register_corridor_stop_handoff(
                symbol=symbol,
                direction="down",
                reference_level=downside_level,
                now_utc=now_utc,
            )

    def _load_stop_lockout_for_day(self, trading_day: date) -> set[str]:
        try:
            raw = json.loads(self._corridor_stop_lockout_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("date") != trading_day.isoformat():
                return set()
            symbols = raw.get("symbols")
            return set(symbols) if isinstance(symbols, list) else set()
        except (FileNotFoundError, Exception):
            return set()

    def _discard_persisted_stop_lockout(self) -> None:
        """Remove the legacy local lockout file.

        Corridor re-entry protection now comes from live broker positions, not a
        persisted local marker.  Keeping the old file around makes restarts look
        like they inherited a same-day stop when the broker has no open legs.
        """
        try:
            self._corridor_stop_lockout_file.unlink()
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("Could not remove legacy corridor stop lockout: %s", exc)

    def _persist_stop_lockout(self) -> None:
        try:
            self._corridor_stop_lockout_file.parent.mkdir(parents=True, exist_ok=True)
            day = (self._state_trading_day or date.today()).isoformat()
            tmp = self._corridor_stop_lockout_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"date": day, "symbols": sorted(self._corridor_stopped_out_symbols)},
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self._corridor_stop_lockout_file)
        except Exception as exc:
            logger.warning("Could not persist corridor stop lockout: %s", exc)

    def _register_corridor_stop_lockout(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any] | None,
        exit_decision: ExitDecision,
    ) -> None:
        if not bool(self.config.corridor_stop_out_locks_symbol_for_day):
            return
        if exit_decision.action != ExitAction.STOP_OUT:
            return
        symbol = str(position_row.get("symbol") or "").strip().upper()
        execution_symbol = symbol
        if isinstance(candidate_data, dict):
            execution_symbol = str(candidate_data.get("symbol") or symbol).strip().upper()
        owners = self._corridor_owner_symbols(
            source_symbol=symbol,
            execution_symbol=execution_symbol,
        )
        logger.info(
            "[index_reaction] Corridor stop-out observed trade=%s owners=%s "
            "(broker positions remain source of truth for re-entry blocks)",
            str(position_row.get("trade_id") or "")[:8],
            sorted(owners),
        )

    async def _corridor_range_failure_exit_decision(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any],
        now_utc: datetime,
    ) -> ExitDecision | None:
        # Range-failure exit is corridor-only: it expects a 4-leg structure
        # with a projected mean-reversion range. Directional credit spreads
        # are 2-leg single-side; the range concept doesn't apply.
        if isinstance(candidate_data, dict):
            strategy = candidate_data.get("strategy")
            if is_directional_spread_strategy(strategy):
                return None
            legs = candidate_data.get("legs")
            if isinstance(legs, list) and len(legs) < 4:
                # Defensive: even without an explicit strategy field, a
                # 2-leg structure cannot be a corridor.
                return None
        projected_range = self._candidate_projected_range(candidate_data)
        if projected_range is None:
            return None
        symbol = str(position_row.get("symbol") or "").strip().upper()
        if not symbol:
            return None
        try:
            bars = await self._fetch_recent_bars(symbol, now_utc)
        except Exception as exc:
            logger.debug(
                "[index_reaction] Corridor range-failure bar fetch failed trade=%s: %s",
                str(position_row.get("trade_id") or "")[:8],
                exc,
            )
            return None
        if not bars:
            return None

        latest_close = float(getattr(bars[-1], "close", 0.0) or 0.0)
        if latest_close <= 0.0:
            return None

        lower_bound, upper_bound = projected_range
        breakout_threshold = float(self.config.breakout_max_distance_pct)
        confirmation_bars = max(int(self.config.confirmation_bars), 1)

        upside_breach = max(latest_close - upper_bound, 0.0) / max(upper_bound, 0.01)
        if upside_breach >= breakout_threshold and _corridor_breakout_confirm(
            bars,
            confirmation_bars=confirmation_bars,
            reference_level=upper_bound,
            direction="up",
        ):
            return ExitDecision(
                action=ExitAction.STOP_OUT,
                reason_codes=[
                    "range_failed_upside",
                    f"breakout_distance={upside_breach:.2%}",
                ],
                severity=RiskSeverity.WARNING,
            )

        downside_breach = max(lower_bound - latest_close, 0.0) / max(lower_bound, 0.01)
        if downside_breach >= breakout_threshold and _corridor_breakout_confirm(
            bars,
            confirmation_bars=confirmation_bars,
            reference_level=lower_bound,
            direction="down",
        ):
            return ExitDecision(
                action=ExitAction.STOP_OUT,
                reason_codes=[
                    "range_failed_downside",
                    f"breakdown_distance={downside_breach:.2%}",
                ],
                severity=RiskSeverity.WARNING,
            )
        return None

    async def _check_predictor_pivot(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any] | None,
        now_utc: datetime,
    ) -> ExitDecision | None:
        """Decide whether to close a directional spread early because the
        direction predictor has flipped against the entry thesis.

        Returns an `ExitDecision` (FORCE_FLAT) if the pivot should fire,
        or None to leave the position untouched. Designed to run BEFORE
        the standard 1.5× stop in the monitor loop so we cap losses
        earlier when the thesis breaks. Bounded by:
          - `direction_predictor_pivot_enabled` flag
          - per-symbol/day max pivots cap
          - minimum hold time (no first-cycle ping-pong)
          - confidence threshold (`direction_predictor_pivot_threshold`)
          - strategy must be a 2-leg directional spread (corridor's
            range_failure_exit handles the corridor case separately)
        """
        if not bool(self.config.direction_predictor_pivot_enabled):
            return None
        if not isinstance(candidate_data, dict):
            return None

        strategy = candidate_data.get("strategy")
        if not is_directional_spread_strategy(strategy):
            return None

        # Day cap: once a symbol has pivoted N times today, hold the line.
        source = self._candidate_trade_source_symbol(
            candidate_data,
            fallback_symbol=str(position_row.get("symbol") or ""),
        )
        normalized = str(source or "").strip().upper()
        already_pivoted = self._predictor_pivot_count_by_symbol.get(normalized, 0)
        max_pivots = int(self.config.direction_predictor_max_pivots_per_day)
        if already_pivoted >= max_pivots:
            return None

        # Min hold time: don't pivot in the first N seconds after entry.
        opened_at_value = position_row.get("opened_at")
        if opened_at_value is not None:
            try:
                if isinstance(opened_at_value, datetime):
                    opened_at = opened_at_value
                else:
                    opened_at = datetime.fromisoformat(str(opened_at_value))
                if opened_at.tzinfo is None:
                    opened_at = opened_at.replace(tzinfo=UTC)
                elapsed = (now_utc - opened_at).total_seconds()
                if elapsed < float(self.config.direction_predictor_pivot_min_hold_seconds):
                    return None
            except Exception:
                # Fail open: bad timestamp doesn't lock the pivot out
                pass

        # Map strategy enum/string to the entry_strategy label the
        # is_thesis_invalidated helper expects.
        from engines.zero_dte.models import StrategyType

        if isinstance(strategy, str):
            try:
                strategy_enum = StrategyType(strategy)
            except ValueError:
                return None
        else:
            strategy_enum = strategy
        if strategy_enum == StrategyType.PUT_CREDIT_SPREAD_0DTE:
            entry_strategy = "bull_put_spread"
        elif strategy_enum == StrategyType.CALL_CREDIT_SPREAD_0DTE:
            entry_strategy = "bear_call_spread"
        else:
            return None

        # Run the predictor with fresh inputs.
        symbol = str(position_row.get("symbol") or source or "").strip().upper()
        if not symbol:
            return None
        try:
            bars = await self._fetch_recent_bars(symbol, now_utc)
        except Exception:
            bars = None

        # Best-effort gamma + session_regime; pivot can fire without them
        # (live_trend on its own is the dominant signal in the predictor).
        gamma_snapshot: GammaRegimeSnapshot | None = None
        session_regime: RangeTrendRegimeSnapshot | None = None
        try:
            current_price = float(position_row.get("current_underlying_price") or 0.0)
            if current_price <= 0.0 and bars:
                current_price = float(getattr(bars[-1], "close", 0.0) or 0.0)
            if current_price > 0.0:
                gamma_snapshot = await self._gamma_provider.get_snapshot(
                    symbol=symbol,
                    price=current_price,
                    as_of=now_utc,
                )
                session_regime = classify_range_trend_regime(
                    bars=bars,
                    current_price=current_price,
                    lookback_bars=self.config.range_trend_lookback_bars,
                    touch_tolerance_pct=self.config.range_trend_touch_tolerance_pct,
                    ma_period=self.config.range_trend_ma_period,
                    ma_slope_lookback_bars=self.config.range_trend_ma_slope_lookback_bars,
                    ma_slope_threshold=self.config.range_trend_ma_slope_threshold,
                    atr_period=self.config.range_trend_atr_period,
                    atr_avg_bars=self.config.range_trend_atr_avg_bars,
                    atr_compression_threshold=self.config.range_trend_atr_compression_threshold,
                    breakout_threshold_pct=self.config.range_trend_breakout_threshold_pct,
                )
        except Exception:
            current_price = 0.0

        await self._refresh_vix_change(now_utc)

        try:
            decision, _inputs = self._run_direction_predictor(
                now_utc=now_utc,
                bars=bars,
                session_regime=session_regime,
                gamma=gamma_snapshot,
                price=current_price,
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Predictor pivot check failed for %s: %s",
                symbol,
                exc,
            )
            return None

        # is_thesis_invalidated returns True only when direction is
        # opposing AND confidence ≥ pivot_threshold.
        from engines.index_reaction.direction_predictor import is_thesis_invalidated

        threshold = float(self.config.direction_predictor_pivot_threshold)
        if not is_thesis_invalidated(
            entry_strategy=entry_strategy,
            current_decision=decision,
            pivot_threshold=threshold,
        ):
            return None

        # Compose a FORCE_FLAT exit decision with predictor-specific
        # reason codes for telemetry.
        return ExitDecision(
            action=ExitAction.FORCE_FLAT,
            reason_codes=[
                "predictor_pivot",
                f"entry_strategy={entry_strategy}",
                f"new_direction={decision.direction}",
                f"new_confidence={decision.confidence:.2f}",
            ],
            severity=RiskSeverity.WARNING,
        )

    def _corridor_leg_symbol_set(self, legs: list[dict[str, Any]]) -> set[str]:
        return {
            str(leg.get("option_symbol") or "").strip().upper()
            for leg in legs
            if str(leg.get("option_symbol") or "").strip()
        }

    def _corridor_option_symbol(
        self,
        *,
        symbol: str,
        right: str,
        expiry: date,
        strike: float,
    ) -> str:
        normalized_right = str(right or "").strip().upper()
        if normalized_right == "CALL":
            normalized_right = "C"
        elif normalized_right == "PUT":
            normalized_right = "P"
        return (
            f"{symbol}{expiry.strftime('%y%m%d')}"
            f"{normalized_right}{int(float(strike) * 1000):08d}"
        ).upper()

    async def _corridor_leg_broker_state(self, option_symbol: str) -> tuple[bool, bool]:
        has_position = False
        get_positions = getattr(self._broker, "get_positions", None)
        if callable(get_positions):
            try:
                positions = await get_positions()
            except Exception:
                positions = []
            for broker_position in positions if isinstance(positions, list) else []:
                broker_symbol = str(getattr(broker_position, "symbol", "") or "").strip().upper()
                if (
                    broker_symbol == option_symbol
                    and int(getattr(broker_position, "qty", 0) or 0) != 0
                ):
                    has_position = True
                    break

        has_open_order = False
        get_orders = getattr(self._broker, "get_orders", None)
        if callable(get_orders):
            try:
                orders = await get_orders(status="open")
            except Exception:
                orders = []
            for order in orders if isinstance(orders, list) else []:
                broker_symbol = str(getattr(order, "symbol", "") or "").strip().upper()
                if broker_symbol == option_symbol:
                    has_open_order = True
                    break

        return has_position, has_open_order

    async def _wait_for_corridor_leg_closeable(self, option_symbol: str) -> bool:
        quiet_polls = 0
        for poll_index in range(CORRIDOR_ROLLBACK_RETRY_POLLS):
            has_position, has_open_order = await self._corridor_leg_broker_state(option_symbol)
            if has_position:
                return True
            if not has_open_order:
                quiet_polls += 1
                if quiet_polls >= 2:
                    return False
            else:
                quiet_polls = 0
            if poll_index < CORRIDOR_ROLLBACK_RETRY_POLLS - 1:
                await asyncio.sleep(CORRIDOR_ROLLBACK_RETRY_DELAY_SECONDS)
        return False

    async def _candidate_has_open_broker_orders(self, candidate_data: dict[str, Any]) -> bool:
        get_orders = getattr(self._broker, "get_orders", None)
        if not callable(get_orders):
            return False
        legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
        if not isinstance(legs, list) or not legs:
            return False
        leg_symbols = self._corridor_leg_symbol_set(legs)
        if not leg_symbols:
            return False
        try:
            orders = await get_orders(status="open")
        except Exception:
            return False
        if not isinstance(orders, list):
            return False
        for order in orders:
            symbol = str(getattr(order, "symbol", "") or "").strip().upper()
            if symbol in leg_symbols:
                return True
        return False

    def _underlying_price_from_chain(self, raw_chain: list[Any]) -> float | None:
        """Extract underlying price from the first chain item's modelGreeks.undPrice."""
        for snap in raw_chain:
            greeks = getattr(snap, "modelGreeks", None)
            if greeks is not None:
                und = getattr(greeks, "undPrice", None)
                if und is not None and float(und) > 0:
                    return round(float(und), 4)
        return None

    def _corridor_chain_map(
        self,
        *,
        candidate_data: dict[str, Any],
        raw_chain: list[Any],
    ) -> dict[tuple[str, float], Any]:
        legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
        if not isinstance(legs, list) or not legs:
            return {}
        expiries = {leg.get("expiry") for leg in legs if leg.get("expiry") is not None}
        chain_map: dict[tuple[str, float], Any] = {}
        for snap in raw_chain:
            contract = getattr(snap, "contract", None)
            if contract is None or getattr(contract, "expiry", None) not in expiries:
                continue
            right = str(getattr(contract, "right", "") or "").upper()
            normalized_right = "CALL" if right in {"C", "CALL"} else "PUT"
            chain_map[
                (normalized_right, round(float(getattr(contract, "strike", 0.0) or 0.0), 4))
            ] = snap
        return chain_map

    def _corridor_debit_to_close(
        self,
        *,
        legs: list[dict[str, Any]],
        chain_map: dict[tuple[str, float], Any],
    ) -> float | None:
        total = 0.0
        for leg in legs:
            right = str(leg.get("right_type") or "").strip().upper()
            strike = round(float(leg.get("strike") or 0.0), 4)
            snap = chain_map.get((right, strike))
            if snap is None:
                return None
            bid = getattr(snap, "bid", None)
            ask = getattr(snap, "ask", None)
            if bid is None or ask is None:
                return None
            quantity = int(leg.get("quantity") or 0)
            if quantity <= 0:
                return None
            if str(leg.get("action") or "").strip().upper() == "SELL":
                total += float(ask) * quantity
            else:
                total -= float(bid) * quantity
        return round(max(total, 0.0), 4)

    def _corridor_close_ordered_legs(self, legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        priority = {
            "short_put": 0,
            "short_call": 1,
            "long_put": 2,
            "long_call": 3,
        }
        return sorted(
            legs,
            key=lambda leg: (
                priority.get(str(leg.get("leg_id") or ""), 99),
                str(leg.get("leg_id") or ""),
            ),
        )

    def _corridor_close_spread_groups(
        self,
        legs: list[dict[str, Any]],
    ) -> list[tuple[str, list[dict[str, Any]]]] | None:
        grouped: dict[str, dict[str, dict[str, Any]]] = {}
        for leg in legs:
            right = str(leg.get("right_type") or "").strip().upper()
            action = str(leg.get("action") or "").strip().upper()
            if right not in {"PUT", "CALL"}:
                return None
            bucket = grouped.setdefault(right, {})
            if action == "SELL":
                bucket["short"] = leg
            elif action == "BUY":
                bucket["long"] = leg
            else:
                return None

        if set(grouped.keys()) != {"PUT", "CALL"}:
            return None

        ordered_groups: list[tuple[str, list[dict[str, Any]]]] = []
        for right in ("PUT", "CALL"):
            bucket = grouped.get(right, {})
            short_leg = bucket.get("short")
            long_leg = bucket.get("long")
            if short_leg is None or long_leg is None:
                return None
            ordered_groups.append((right, [short_leg, long_leg]))
        return ordered_groups

    async def _refresh_close_order_fills(
        self,
        records: list[dict[str, Any]],
    ) -> tuple[float, int]:
        """Re-fetch close orders by id and recompute the actual exit debit.

        Returns (exit_debit_total_in_dollars, fill_count). For 'spread' records
        (multi-leg mleg orders) each fully-filled order accounts for 2 legs.
        For 'leg' records (single-leg fallback path) buy fills add to the
        debit, sell fills subtract. The function is best-effort: any per-order
        fetch error is swallowed so a transient broker hiccup can't block the
        close-bookkeeping path. Callers must check fill_count vs expected leg
        count before trusting the returned debit.
        """
        # Prefer the broker's public get_order; fall back to the connector's
        # private one only if the broker doesn't expose it. Avoids reaching into
        # broker internals when a clean abstraction is available.
        broker_get_order = getattr(self._broker, "get_order", None)
        if callable(broker_get_order):
            get_order = broker_get_order
        else:
            connector = getattr(self._broker, "_alpaca", None)
            get_order = getattr(connector, "get_order", None) if connector is not None else None
            if not callable(get_order):
                return 0.0, 0
        total_debit = 0.0
        fill_count = 0
        for record in records:
            order_id = str(record.get("order_id") or "")
            if not order_id:
                continue
            try:
                refreshed = await get_order(order_id)
            except Exception as exc:
                logger.warning(
                    "[index_reaction] Close order refresh failed order=%s: %s",
                    order_id[:8],
                    exc,
                )
                continue
            if not isinstance(refreshed, dict):
                continue
            status = str(refreshed.get("status") or "").lower()
            if status != "filled":
                continue
            kind = record.get("kind")
            qty = int(record.get("qty") or 0)
            if kind == "spread":
                # mleg parent: filled_avg_price is the net debit per spread.
                # Walk the legs array if present so we get authoritative per-leg fills.
                fill_price = abs(float(refreshed.get("filled_avg_price") or 0.0))
                if fill_price > 0.0:
                    total_debit += fill_price * qty
                    fill_count += 2
                    continue
                legs_data = refreshed.get("legs") or []
                if isinstance(legs_data, list) and len(legs_data) >= 2:
                    leg_net = 0.0
                    legs_filled = 0
                    for leg in legs_data:
                        leg_status = str(leg.get("status") or "").lower()
                        if leg_status != "filled":
                            continue
                        leg_price = float(leg.get("filled_avg_price") or 0.0)
                        leg_qty = int(leg.get("filled_qty") or qty)
                        leg_side = str(leg.get("side") or "").lower()
                        if leg_side == "buy":
                            leg_net += leg_price * leg_qty
                        else:
                            leg_net -= leg_price * leg_qty
                        legs_filled += 1
                    if legs_filled >= 2:
                        total_debit += max(leg_net, 0.0)
                        fill_count += legs_filled
            elif kind == "leg":
                fill_price = float(refreshed.get("filled_avg_price") or 0.0)
                if fill_price <= 0.0:
                    continue
                side = str(record.get("side") or "").lower()
                if side == "buy":
                    total_debit += fill_price * qty
                else:
                    total_debit -= fill_price * qty
                fill_count += 1
        return total_debit, fill_count

    async def _close_open_corridor_position(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any],
        exit_decision: ExitDecision,
        now_utc: datetime,
        estimated_debit_to_close: float | None = None,
    ) -> bool:
        legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
        if not isinstance(legs, list) or not legs:
            # No leg data available — treat as phantom: close in DB without broker orders.
            entry_credit = float(position_row.get("entry_credit") or 0.0)
            exit_debit = float(
                estimated_debit_to_close
                if estimated_debit_to_close is not None
                else position_row.get("current_debit_to_close") or 0.0
            )
            realized_pnl = round(entry_credit - (exit_debit * 100.0), 2)
            logger.warning(
                "[index_reaction] Corridor close no legs trade=%s — phantom DB close pnl=%+.2f reason=%s",
                str(position_row.get("trade_id") or "")[:8],
                realized_pnl,
                exit_decision.action.value,
            )
            await zero_dte_persistence.save_position_close(
                trade_id=str(position_row.get("trade_id") or ""),
                exit_debit=exit_debit,
                realized_pnl=realized_pnl,
                exit_reason=exit_decision.action.value,
                closed_at=now_utc,
            )
            self._release_corridor_peak_capture(str(position_row.get("trade_id") or ""))
            self._register_corridor_stop_lockout(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=exit_decision,
            )
            symbol = str(position_row.get("symbol") or "")
            outcome = "WIN" if realized_pnl >= 0 else "LOSS"
            asyncio.create_task(
                _tg(
                    f"INDEX CORRIDOR CLOSED  [{outcome}]\n"
                    f"Symbol: {symbol}  Reason: {exit_decision.action.value}\n"
                    f"Realized P&L: ${realized_pnl:+.2f}"
                )
            )
            return True

        use_market_order = bool(getattr(settings, "is_paper", False))
        actual_exit_debit = 0.0
        actual_fill_count = 0
        total_close_legs = len(legs)
        # Track close order IDs so we can re-fetch their actual fill prices
        # after the broker settles them. The response at submission often has
        # filled_avg_price=0 for market orders; the post-settlement re-fetch
        # is what makes realized_pnl logging accurate.
        close_order_records: list[dict[str, Any]] = []
        spread_groups = self._corridor_close_spread_groups(legs)
        if spread_groups is not None:
            for right, spread_legs in spread_groups:
                short_leg, long_leg = spread_legs
                short_qty = int(short_leg.get("quantity") or 0)
                long_qty = int(long_leg.get("quantity") or 0)
                if short_qty <= 0 or long_qty <= 0 or short_qty != long_qty:
                    logger.error(
                        "[index_reaction] Corridor close invalid spread quantity trade=%s right=%s short_qty=%s long_qty=%s",
                        str(position_row.get("trade_id") or "")[:8],
                        right,
                        short_qty,
                        long_qty,
                    )
                    return False
                try:
                    order = await self._broker.place_multi_leg_option_order(
                        underlying=str(position_row.get("symbol") or ""),
                        legs=[
                            {
                                "right": right,
                                "expiry": short_leg["expiry"],
                                "strike": float(short_leg["strike"]),
                                "side": "buy",
                                "position_intent": "buy_to_close",
                            },
                            {
                                "right": right,
                                "expiry": long_leg["expiry"],
                                "strike": float(long_leg["strike"]),
                                "side": "sell",
                                "position_intent": "sell_to_close",
                            },
                        ],
                        qty=short_qty,
                        net_limit_price=None if use_market_order else None,
                    )
                    fill_price = abs(float(getattr(order, "filled_avg_price", 0.0) or 0.0))
                    if fill_price > 0.0:
                        actual_fill_count += 2
                        actual_exit_debit += fill_price * short_qty
                    order_id = str(getattr(order, "order_id", "") or "")
                    if order_id:
                        close_order_records.append(
                            {"kind": "spread", "order_id": order_id, "qty": short_qty}
                        )
                    logger.info(
                        "[index_reaction] Corridor close spread trade=%s right=%s short=%.2f long=%.2f qty=%s status=%s order=%s",
                        str(position_row.get("trade_id") or "")[:8],
                        right,
                        float(short_leg.get("strike") or 0.0),
                        float(long_leg.get("strike") or 0.0),
                        short_qty,
                        getattr(order, "status", ""),
                        getattr(order, "order_id", ""),
                    )
                except httpx.HTTPStatusError as http_exc:
                    if (
                        http_exc.response.status_code == 422
                        and "position intent" in http_exc.response.text.lower()
                    ):
                        logger.warning(
                            "[index_reaction] Corridor close 422 phantom trade=%s right=%s "
                            "— position not found in this account, marking closed",
                            str(position_row.get("trade_id") or "")[:8],
                            right,
                        )
                        break
                    logger.error(
                        "[index_reaction] Corridor close failed trade=%s right=%s: %s",
                        str(position_row.get("trade_id") or "")[:8],
                        right,
                        http_exc,
                    )
                    return False
                except Exception as exc:
                    logger.error(
                        "[index_reaction] Corridor close failed trade=%s right=%s: %s",
                        str(position_row.get("trade_id") or "")[:8],
                        right,
                        exc,
                    )
                    return False
        else:
            ordered_legs = self._corridor_close_ordered_legs(legs)
            for leg in ordered_legs:
                close_side = (
                    "buy" if str(leg.get("action") or "").strip().upper() == "SELL" else "sell"
                )
                quantity = int(leg.get("quantity") or 0)
                if quantity <= 0:
                    logger.error(
                        "[index_reaction] Corridor close invalid quantity trade=%s leg=%s qty=%s",
                        str(position_row.get("trade_id") or "")[:8],
                        leg.get("leg_id"),
                        quantity,
                    )
                    return False
                try:
                    order = await self._broker.place_option_order(
                        symbol=str(position_row.get("symbol") or ""),
                        right=str(leg.get("right_type") or ""),
                        expiry=leg["expiry"],
                        strike=float(leg["strike"]),
                        qty=quantity,
                        side=close_side,
                        order_type="market" if use_market_order else "limit",
                        limit_price=None,
                        position_intent="buy_to_close" if close_side == "buy" else "sell_to_close",
                    )
                    fill_price = float(getattr(order, "filled_avg_price", 0.0) or 0.0)
                    if fill_price > 0.0:
                        actual_fill_count += 1
                        if close_side == "buy":
                            actual_exit_debit += fill_price * quantity
                        else:
                            actual_exit_debit -= fill_price * quantity
                    order_id = str(getattr(order, "order_id", "") or "")
                    if order_id:
                        close_order_records.append(
                            {
                                "kind": "leg",
                                "order_id": order_id,
                                "qty": quantity,
                                "side": close_side,
                            }
                        )
                    logger.info(
                        "[index_reaction] Corridor close leg trade=%s leg=%s side=%s strike=%.2f qty=%s status=%s order=%s",
                        str(position_row.get("trade_id") or "")[:8],
                        leg.get("leg_id"),
                        close_side,
                        float(leg.get("strike") or 0.0),
                        quantity,
                        getattr(order, "status", ""),
                        getattr(order, "order_id", ""),
                    )
                except httpx.HTTPStatusError as http_exc:
                    # 422 "position intent mismatch" means the position doesn't exist in
                    # this broker account (e.g. opened on a different account before the
                    # index-account split).  Treat it as a phantom close — the position is
                    # already gone from the broker's perspective; clean it up in the DB.
                    if (
                        http_exc.response.status_code == 422
                        and "position intent" in http_exc.response.text.lower()
                    ):
                        logger.warning(
                            "[index_reaction] Corridor close 422 phantom trade=%s leg=%s "
                            "— position not found in this account, marking closed",
                            str(position_row.get("trade_id") or "")[:8],
                            leg.get("leg_id"),
                        )
                        break  # skip remaining legs and fall through to DB close
                    logger.error(
                        "[index_reaction] Corridor close failed trade=%s leg=%s: %s",
                        str(position_row.get("trade_id") or "")[:8],
                        leg.get("leg_id"),
                        http_exc,
                    )
                    return False
                except Exception as exc:
                    logger.error(
                        "[index_reaction] Corridor close failed trade=%s leg=%s: %s",
                        str(position_row.get("trade_id") or "")[:8],
                        leg.get("leg_id"),
                        exc,
                    )
                    return False

        await asyncio.sleep(1.0)
        if await self._candidate_has_open_broker_orders(candidate_data):
            logger.info(
                "[index_reaction] Corridor close pending trade=%s reason=%s",
                str(position_row.get("trade_id") or "")[:8],
                exit_decision.action.value,
            )
            return False

        get_positions = getattr(self._broker, "get_positions", None)
        if callable(get_positions):
            try:
                broker_positions = await get_positions()
            except Exception:
                broker_positions = []
            leg_symbols = self._corridor_leg_symbol_set(legs)
            for broker_position in broker_positions if isinstance(broker_positions, list) else []:
                broker_symbol = str(getattr(broker_position, "symbol", "") or "").strip().upper()
                if (
                    broker_symbol in leg_symbols
                    and int(getattr(broker_position, "qty", 0) or 0) != 0
                ):
                    logger.info(
                        "[index_reaction] Corridor close still working trade=%s position=%s qty=%s",
                        str(position_row.get("trade_id") or "")[:8],
                        broker_symbol,
                        int(getattr(broker_position, "qty", 0) or 0),
                    )
                    return False

        # Re-fetch close orders that didn't report a fill price at submission
        # time (common for market orders). The post-sleep verification above
        # already confirmed all close orders have settled, so the broker now
        # has authoritative filled_avg_price values for each.
        if close_order_records and actual_fill_count < total_close_legs:
            (
                refreshed_exit_debit,
                refreshed_fill_count,
            ) = await self._refresh_close_order_fills(close_order_records)
            if refreshed_fill_count >= total_close_legs:
                actual_exit_debit = refreshed_exit_debit
                actual_fill_count = refreshed_fill_count

        entry_credit = float(position_row.get("entry_credit") or 0.0)
        use_actual_exit_debit = actual_fill_count == total_close_legs and total_close_legs > 0
        exit_debit = (
            round(max(actual_exit_debit, 0.0), 4)
            if use_actual_exit_debit
            else float(
                estimated_debit_to_close
                if estimated_debit_to_close is not None
                else position_row.get("current_debit_to_close") or 0.0
            )
        )
        realized_pnl = round(entry_credit - (exit_debit * 100.0), 2)
        await zero_dte_persistence.save_position_close(
            trade_id=str(position_row.get("trade_id") or ""),
            exit_debit=exit_debit,
            realized_pnl=realized_pnl,
            exit_reason=exit_decision.action.value,
            closed_at=now_utc,
        )
        self._release_corridor_peak_capture(str(position_row.get("trade_id") or ""))
        await self._maybe_register_corridor_stop_handoff(
            position_row=position_row,
            candidate_data=candidate_data,
            now_utc=now_utc,
            exit_decision=exit_decision,
        )
        self._register_corridor_stop_lockout(
            position_row=position_row,
            candidate_data=candidate_data,
            exit_decision=exit_decision,
        )
        logger.info(
            "[index_reaction] Corridor closed trade=%s reason=%s exit_debit=%.2f realized_pnl=%+.2f",
            str(position_row.get("trade_id") or "")[:8],
            exit_decision.action.value,
            exit_debit,
            realized_pnl,
        )
        symbol = str(position_row.get("symbol") or "")
        entry_credit = float(position_row.get("entry_credit") or 0.0)
        outcome = "WIN" if realized_pnl >= 0 else "LOSS"
        asyncio.create_task(
            _tg(
                f"INDEX CORRIDOR CLOSED  [{outcome}]\n"
                f"Symbol: {symbol}  Reason: {exit_decision.action.value}\n"
                f"Entry credit: ${entry_credit:.0f}  Exit debit: ${exit_debit * 100:.0f}\n"
                f"Realized P&L: ${realized_pnl:+.2f}"
            )
        )
        return True

    async def _monitor_open_corridor_position(
        self,
        *,
        position_row: dict[str, Any],
        candidate_data: dict[str, Any],
        now_utc: datetime,
    ) -> bool:
        if await self._candidate_has_open_broker_orders(candidate_data):
            logger.info(
                "[index_reaction] Corridor order still pending trade=%s",
                str(position_row.get("trade_id") or "")[:8],
            )
            return False

        legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
        leg_symbols = self._corridor_leg_symbol_set(legs)
        broker_positions = []
        get_positions = getattr(self._broker, "get_positions", None)
        if callable(get_positions):
            try:
                broker_positions = await get_positions()
            except Exception:
                broker_positions = []

        latest_expiry: date | None = None
        if isinstance(legs, list):
            expiries = [
                leg.get("expiry") for leg in legs if isinstance(leg, dict) and leg.get("expiry")
            ]
            normalized_expiries: list[date] = []
            for expiry in expiries:
                if isinstance(expiry, datetime):
                    normalized_expiries.append(expiry.date())
                elif isinstance(expiry, date):
                    normalized_expiries.append(expiry)
            if normalized_expiries:
                latest_expiry = max(normalized_expiries)

        if latest_expiry is not None and latest_expiry < now_utc.date():
            still_open_symbols: list[str] = []
            for broker_position in broker_positions if isinstance(broker_positions, list) else []:
                broker_symbol = str(getattr(broker_position, "symbol", "") or "").strip().upper()
                if (
                    broker_symbol in leg_symbols
                    and int(getattr(broker_position, "qty", 0) or 0) != 0
                ):
                    still_open_symbols.append(broker_symbol)
            if not still_open_symbols:
                entry_credit = float(position_row.get("entry_credit") or 0.0)
                exit_debit = float(position_row.get("current_debit_to_close") or 0.0)
                realized_pnl = round(entry_credit - (exit_debit * 100.0), 2)
                logger.warning(
                    "[index_reaction] Corridor stale expired trade=%s expiry=%s — no broker legs remain, closing phantom",
                    str(position_row.get("trade_id") or "")[:8],
                    latest_expiry.isoformat(),
                )
                await zero_dte_persistence.save_position_close(
                    trade_id=str(position_row.get("trade_id") or ""),
                    exit_debit=exit_debit,
                    realized_pnl=realized_pnl,
                    exit_reason="expired_no_broker_position",
                    closed_at=now_utc,
                )
                self._release_corridor_peak_capture(str(position_row.get("trade_id") or ""))
                return True

        range_failure_exit = await self._corridor_range_failure_exit_decision(
            position_row=position_row,
            candidate_data=candidate_data,
            now_utc=now_utc,
        )
        if range_failure_exit is not None:
            logger.info(
                "[index_reaction] Corridor range failed trade=%s reasons=%s",
                str(position_row.get("trade_id") or "")[:8],
                list(range_failure_exit.reason_codes),
            )
            closed = await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=range_failure_exit,
                now_utc=now_utc,
            )
            if closed:
                source_symbol = self._candidate_trade_source_symbol(
                    candidate_data,
                    fallback_symbol=str(position_row.get("symbol") or ""),
                )
                self._register_directional_reentry_cooldown(
                    symbols=self._corridor_owner_symbols(
                        source_symbol=source_symbol,
                        execution_symbol=str(position_row.get("symbol") or ""),
                    ),
                    now_utc=now_utc,
                )
            return closed

        # Pivot watcher: directional spreads only. Closes the position
        # early when the direction predictor flips against the entry
        # thesis at high conviction. Runs BEFORE the standard 1.5x stop
        # so we cap losses earlier when the thesis breaks.
        pivot_exit = await self._check_predictor_pivot(
            position_row=position_row,
            candidate_data=candidate_data,
            now_utc=now_utc,
        )
        if pivot_exit is not None:
            logger.info(
                "[index_reaction] Predictor pivot fired trade=%s reasons=%s",
                str(position_row.get("trade_id") or "")[:8],
                list(pivot_exit.reason_codes),
            )
            closed = await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=pivot_exit,
                now_utc=now_utc,
            )
            if closed:
                # Increment pivot counter so the daily cap bites
                source = self._candidate_trade_source_symbol(
                    candidate_data,
                    fallback_symbol=str(position_row.get("symbol") or ""),
                )
                normalized = str(source or "").strip().upper()
                self._predictor_pivot_count_by_symbol[normalized] = (
                    self._predictor_pivot_count_by_symbol.get(normalized, 0) + 1
                )
                # Auto-reopen happens NATURALLY in the next orchestration
                # cycle: `_preview_iron_corridor_candidate` runs, predictor
                # produces the new direction, router routes to the opposite
                # spread. The pivot exit uses FORCE_FLAT (not STOP_OUT) so
                # `_register_corridor_stop_lockout` doesn't block reentry.
            return closed

        phase = self._timing_engine.get_phase(now_utc)
        if self._timing_engine.should_force_flat(now_utc):
            exit_decision = ExitDecision(
                action=ExitAction.FORCE_FLAT,
                reason_codes=["force_flat_time"],
                severity=RiskSeverity.WARNING,
            )
            return await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=exit_decision,
                now_utc=now_utc,
            )

        try:
            raw_chain = await self._broker.get_option_chain(str(position_row.get("symbol") or ""))
        except Exception as exc:
            logger.warning(
                "[index_reaction] Corridor monitor chain fetch failed trade=%s: %s",
                str(position_row.get("trade_id") or "")[:8],
                exc,
            )
            return False

        if not isinstance(legs, list) or not legs:
            logger.warning(
                "[index_reaction] Corridor monitor no legs trade=%s — skipping mark",
                str(position_row.get("trade_id") or "")[:8],
            )
            return False
        chain_map = self._corridor_chain_map(candidate_data=candidate_data, raw_chain=raw_chain)
        debit_to_close = self._corridor_debit_to_close(legs=legs, chain_map=chain_map)
        if debit_to_close is None:
            logger.info(
                "[index_reaction] Corridor mark unavailable trade=%s reason=insufficient_chain_data",
                str(position_row.get("trade_id") or "")[:8],
            )
            return False

        entry_credit = float(position_row.get("entry_credit") or 0.0)
        current_pnl = round(entry_credit - (debit_to_close * 100.0), 2)
        profit_capture = current_pnl / entry_credit if entry_credit > 0 else 0.0
        leg_quantity = max(int(legs[0].get("quantity") or 0), 1)
        debit_per_condor = round(debit_to_close / leg_quantity, 4)

        underlying_price = self._underlying_price_from_chain(raw_chain)
        short_put_dist: float | None = None
        short_call_dist: float | None = None
        if underlying_price is not None:
            for leg in legs:
                action = str(leg.get("action") or "").strip().upper()
                right = str(leg.get("right_type") or "").strip().upper()
                strike = float(leg.get("strike") or 0.0)
                if action == "SELL" and right == "PUT" and strike > 0:
                    short_put_dist = round(underlying_price - strike, 4)
                elif action == "SELL" and right == "CALL" and strike > 0:
                    short_call_dist = round(strike - underlying_price, 4)

        await zero_dte_persistence.save_position_mark(
            trade_id=str(position_row.get("trade_id") or ""),
            debit_to_close=debit_to_close,
            pnl=current_pnl,
            phase=phase.value,
            short_put_distance_points=short_put_dist,
            short_call_distance_points=short_call_dist,
        )
        logger.info(
            "[index_reaction] Corridor mark trade=%s debit_total=%.2f debit_per_condor=%.4f qty=%d pnl=%+.2f capture=%.0f%%",
            str(position_row.get("trade_id") or "")[:8],
            debit_to_close,
            debit_per_condor,
            leg_quantity,
            current_pnl,
            profit_capture * 100.0,
        )

        target_pct = self._corridor_profit_target_pct()
        runner_enabled = bool(getattr(self.config, "corridor_profit_runner_enabled", False))
        runner_activation_pct = self._corridor_runner_activation_pct()
        runner_floor_pct = self._corridor_runner_trailing_floor_pct()
        previous_capture = self._corridor_previous_profit_capture(
            position_row=position_row,
            entry_credit=entry_credit,
        )
        high_capture = max(
            profit_capture,
            previous_capture if previous_capture is not None else profit_capture,
        )
        trade_id = str(position_row.get("trade_id") or "")
        peak_capture = self._record_corridor_peak_capture(
            trade_id=trade_id, profit_capture=profit_capture
        )

        if (
            runner_enabled
            and high_capture >= runner_activation_pct
            and profit_capture <= runner_floor_pct
        ):
            return await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=ExitDecision(
                    action=ExitAction.TAKE_PROFIT,
                    reason_codes=[
                        f"profit_trailing_floor_{profit_capture:.0%}",
                        f"high_capture_{high_capture:.0%}",
                    ],
                ),
                now_utc=now_utc,
                estimated_debit_to_close=debit_to_close,
            )

        early_runner_enabled = bool(getattr(self.config, "corridor_early_runner_enabled", False))
        if early_runner_enabled:
            early_activation_pct = self._corridor_early_runner_activation_pct()
            early_giveback_pct = self._corridor_early_runner_giveback_pct()
            # Yield ownership to the +50% runner only when it is actually armed.
            # If `corridor_profit_runner_enabled=False`, the early tier owns
            # trades regardless of peak — otherwise a trade that peaks above
            # 50% would be abandoned by both tiers.
            yield_to_runner = runner_enabled and peak_capture >= runner_activation_pct
            if (
                peak_capture >= early_activation_pct
                and not yield_to_runner
                and profit_capture <= peak_capture - early_giveback_pct
            ):
                return await self._close_open_corridor_position(
                    position_row=position_row,
                    candidate_data=candidate_data,
                    exit_decision=ExitDecision(
                        action=ExitAction.TAKE_PROFIT,
                        reason_codes=[
                            f"early_runner_giveback_{profit_capture:.0%}",
                            f"peak_capture_{peak_capture:.0%}",
                        ],
                    ),
                    now_utc=now_utc,
                    estimated_debit_to_close=debit_to_close,
                )

        if profit_capture >= target_pct:
            return await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=ExitDecision(
                    action=ExitAction.TAKE_PROFIT,
                    reason_codes=[f"profit_capture_{profit_capture:.0%}"],
                ),
                now_utc=now_utc,
                estimated_debit_to_close=debit_to_close,
            )
        if runner_enabled and profit_capture >= runner_activation_pct:
            runner_hold, runner_reason = await self._corridor_runner_hold_reason(
                position_row=position_row,
                candidate_data=candidate_data,
                now_utc=now_utc,
            )
            if runner_hold:
                logger.info(
                    "[index_reaction] Corridor runner holding trade=%s capture=%.0f%% target=%.0f%% reason=%s",
                    str(position_row.get("trade_id") or "")[:8],
                    profit_capture * 100.0,
                    target_pct * 100.0,
                    runner_reason,
                )
                return False
            return await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=ExitDecision(
                    action=ExitAction.TAKE_PROFIT,
                    reason_codes=[
                        f"profit_capture_{profit_capture:.0%}",
                        runner_reason,
                    ],
                ),
                now_utc=now_utc,
                estimated_debit_to_close=debit_to_close,
            )
        stop_multiple = float(
            getattr(self.config, "corridor_stop_loss_multiple", CORRIDOR_STOP_LOSS_MULTIPLE)
            or CORRIDOR_STOP_LOSS_MULTIPLE
        )
        # Defensive clamp — Pydantic already bounds the field 1.0×–5.0× at
        # config load, but model_config has frozen=False so attribute writes
        # post-load could bypass that. Clamp here as the last line of defense.
        stop_multiple = max(1.0, min(5.0, stop_multiple))
        if debit_to_close * 100.0 >= entry_credit * stop_multiple:
            return await self._close_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                exit_decision=ExitDecision(
                    action=ExitAction.STOP_OUT,
                    reason_codes=[f"stop_loss_{stop_multiple:g}x_credit"],
                    severity=RiskSeverity.WARNING,
                ),
                now_utc=now_utc,
                estimated_debit_to_close=debit_to_close,
            )
        return False

    async def _manage_open_corridor_positions(self, *, now_utc: datetime) -> set[str]:
        try:
            open_positions = await zero_dte_persistence.get_open_positions()
        except Exception as exc:
            logger.warning("[index_reaction] Failed loading open corridor positions: %s", exc)
            return set()
        if not isinstance(open_positions, list) or not open_positions:
            return set()

        managed_symbols: set[str] = set()
        for position_row in open_positions:
            if not isinstance(position_row, dict):
                continue
            trade_id = str(position_row.get("trade_id") or "").strip()
            if not trade_id:
                continue
            candidate_data = await zero_dte_persistence.get_candidate_for_trade(trade_id)
            if not self._is_index_reaction_corridor_candidate_data(candidate_data):
                continue
            source_symbol = self._candidate_trade_source_symbol(
                candidate_data,
                fallback_symbol=str(position_row.get("symbol") or ""),
            )
            owner_symbols = self._corridor_owner_symbols(
                source_symbol=source_symbol,
                execution_symbol=str(position_row.get("symbol") or ""),
            )
            closed = await self._monitor_open_corridor_position(
                position_row=position_row,
                candidate_data=candidate_data,
                now_utc=now_utc,
            )
            if not closed:
                managed_symbols.update(owner_symbols)
        return managed_symbols

    async def _preview_iron_corridor_candidate(
        self,
        *,
        symbol: str,
        price: float,
        positioning: SessionPositioningSnapshot,
        gamma: GammaRegimeSnapshot | None,
        now_utc: datetime,
        bars: list[Any] | None = None,
        session_regime: RangeTrendRegimeSnapshot | None = None,
    ) -> None:
        policy = self._corridor_policy_for_symbol(symbol)
        if policy is None:
            return

        # Hard gate: the index account has its own daily loss cap. Refresh
        # P&L from the broker each cycle (~1 HTTP call) and fire the kill
        # switch if breached. The check is in-process only — no DB writes —
        # so this account stays isolated from the equity-options kill switch
        # in run_paper.
        #
        # Fail-closed semantics: if the broker query raises, we cannot trust
        # the cap and must block this cycle's entry. Setting the local
        # ``triggered`` to True (rather than mutating the kill switch's
        # in-memory flag) keeps the next cycle eligible to retry once the
        # broker is healthy again — short transient blips don't lock the
        # account out for the rest of the day.
        kill_switch_skip_reason: str | None = None
        try:
            if await self._kill_switch.evaluate():
                kill_switch_skip_reason = "kill_switch_active"
        except Exception as exc:
            logger.warning(
                "[index_reaction] Kill switch evaluate failed for %s — failing closed: %s",
                symbol,
                exc,
            )
            kill_switch_skip_reason = "kill_switch_evaluate_error"
        if kill_switch_skip_reason is not None:
            logger.info(
                "[index_reaction] Iron corridor skipped %s reasons=['%s']",
                symbol,
                kill_switch_skip_reason,
            )
            self._last_corridor_plan_by_symbol.pop(symbol, None)
            self._last_corridor_candidate_by_symbol.pop(symbol, None)
            return

        plan, reasons = build_index_iron_corridor_plan(
            symbol=symbol,
            price=price,
            positioning=positioning,
            gamma=gamma,
            as_of=now_utc,
            policy=policy,
        )
        if plan is None:
            logger.info(
                "[index_reaction] Iron corridor skipped %s exec=%s reasons=%s",
                symbol,
                policy.execution_symbol,
                reasons,
            )
            self._last_corridor_plan_by_symbol.pop(symbol, None)
            self._last_corridor_candidate_by_symbol.pop(symbol, None)
            return

        block_reason = self._corridor_pretrade_block_reason(
            positioning=positioning,
            plan=plan,
            bars=bars,
            session_regime=session_regime,
        )
        if block_reason:
            logger.info(
                "[index_reaction] Iron corridor skipped %s exec=%s reasons=%s",
                symbol,
                policy.execution_symbol,
                [*reasons, block_reason],
            )
            self._last_corridor_plan_by_symbol.pop(symbol, None)
            self._last_corridor_candidate_by_symbol.pop(symbol, None)
            return

        self._last_corridor_plan_by_symbol[symbol] = plan

        # Refresh VIX proxy before predictor evaluation.
        await self._refresh_vix_change(now_utc)

        # Run direction predictor once for both routing and telemetry.
        try:
            predictor_decision, predictor_inputs = self._run_direction_predictor(
                now_utc=now_utc,
                bars=bars,
                session_regime=session_regime,
                gamma=gamma,
                price=price,
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Direction predictor failed for %s — falling back to legacy router: %s",
                symbol,
                exc,
            )
            predictor_decision = None
            predictor_inputs = None

        try:
            raw_chain = await self._broker.get_option_chain(plan.execution_symbol)
            chain = self._option_chain_quotes_from_snapshots(raw_chain)
            spread_route = self._should_route_to_directional_spread(
                now_utc,
                bars=bars,
                session_regime=session_regime,
                gamma=gamma,
                price=price,
                precomputed_decision=predictor_decision,
            )
            candidate = None
            if spread_route is not None:
                spread_policy = self._directional_spread_policy_for_symbol(symbol)
                if spread_policy is not None:
                    try:
                        if spread_route == "bull_put":
                            candidate = build_bull_put_spread_candidate(
                                symbol=spread_policy.execution_symbol,
                                spot_price=price,
                                chain=chain,
                                snapshot_time=now_utc,
                                policy=spread_policy,
                                reason_codes=[
                                    f"source_symbol={symbol}",
                                    "morning_high_conviction_bullish",
                                ],
                            )
                        else:  # bear_call
                            candidate = build_bear_call_spread_candidate(
                                symbol=spread_policy.execution_symbol,
                                spot_price=price,
                                chain=chain,
                                snapshot_time=now_utc,
                                policy=spread_policy,
                                reason_codes=[
                                    f"source_symbol={symbol}",
                                    "morning_high_conviction_bearish",
                                ],
                            )
                        logger.info(
                            "[index_reaction] Routed to directional spread %s "
                            "exec=%s side=%s spot=%.2f credit=%.2f width=%.2f reasons=%s",
                            symbol,
                            candidate.symbol,
                            spread_route,
                            price,
                            float(candidate.entry_net_credit),
                            float(candidate.width_points),
                            list(candidate.reason_codes),
                        )
                    except ValueError as exc:
                        # Spread builder failed (no eligible strikes / credit
                        # below floor / etc). Fall back to corridor path.
                        logger.info(
                            "[index_reaction] Directional spread build failed for %s "
                            "(%s) — falling back to corridor",
                            symbol,
                            exc,
                        )
                        candidate = None
            if candidate is None:
                candidate = build_iron_corridor_candidate(
                    plan=plan,
                    chain=chain,
                    snapshot_time=now_utc,
                    policy=policy,
                    reason_codes=[f"source_symbol={symbol}"],
                )
        except Exception as exc:
            diagnostics = diagnose_iron_corridor_candidate_failure(
                plan=plan,
                chain=chain,
                snapshot_time=now_utc,
                policy=policy,
            )
            logger.info(
                "[index_reaction] Iron corridor plan %s exec=%s bias=%s range=%.2f-%.2f "
                "support=%.2f resistance=%.2f gamma=%s confidence=%.2f "
                "candidate_unavailable=%s diag=%s",
                symbol,
                plan.execution_symbol,
                plan.directional_bias,
                plan.lower_bound,
                plan.upper_bound,
                plan.support_reference or 0.0,
                plan.resistance_reference or 0.0,
                plan.gamma_regime,
                plan.confidence,
                exc,
                diagnostics,
            )
            # Fallback: when corridor construction fails due to missing
            # strikes on one side, attempt a directional spread using
            # the plan's bias (which already passed pretrade checks).
            if bool(self.config.directional_spread_enabled) and plan.directional_bias in {
                "bullish",
                "bearish",
            }:
                fallback_side = "bull_put" if plan.directional_bias == "bullish" else "bear_call"
                spread_policy = self._directional_spread_policy_for_symbol(symbol)
                if spread_policy is not None:
                    try:
                        if fallback_side == "bull_put":
                            candidate = build_bull_put_spread_candidate(
                                symbol=spread_policy.execution_symbol,
                                spot_price=price,
                                chain=chain,
                                snapshot_time=now_utc,
                                policy=spread_policy,
                                reason_codes=[
                                    f"source_symbol={symbol}",
                                    "corridor_fallback_directional",
                                    f"corridor_failure={exc}",
                                ],
                            )
                        else:
                            candidate = build_bear_call_spread_candidate(
                                symbol=spread_policy.execution_symbol,
                                spot_price=price,
                                chain=chain,
                                snapshot_time=now_utc,
                                policy=spread_policy,
                                reason_codes=[
                                    f"source_symbol={symbol}",
                                    "corridor_fallback_directional",
                                    f"corridor_failure={exc}",
                                ],
                            )
                        logger.info(
                            "[index_reaction] Corridor failed → directional spread fallback %s "
                            "exec=%s side=%s spot=%.2f credit=%.2f width=%.2f plan_bias=%s "
                            "plan_confidence=%.2f reasons=%s",
                            symbol,
                            candidate.symbol,
                            fallback_side,
                            price,
                            float(candidate.entry_net_credit),
                            float(candidate.width_points),
                            plan.directional_bias,
                            plan.confidence,
                            list(candidate.reason_codes),
                        )
                        self._last_corridor_candidate_by_symbol[symbol] = candidate
                        # Write predictor telemetry for the fallback path
                        if (
                            bool(self.config.direction_predictor_telemetry_enabled)
                            and predictor_decision is not None
                            and predictor_inputs is not None
                        ):
                            try:
                                from engines.zero_dte.models import StrategyType

                                if candidate.strategy == StrategyType.PUT_CREDIT_SPREAD_0DTE:
                                    selected = "bull_put_spread"
                                elif candidate.strategy == StrategyType.CALL_CREDIT_SPREAD_0DTE:
                                    selected = "bear_call_spread"
                                else:
                                    selected = "corridor_fallback"
                                append_predictor_telemetry_row(
                                    path=str(self.config.direction_predictor_telemetry_path),
                                    ts=now_utc,
                                    symbol=symbol,
                                    spot_price=price,
                                    inputs=predictor_inputs,
                                    decision=predictor_decision,
                                    selected_strategy=selected,
                                    router_admitted=True,
                                )
                            except Exception:
                                pass
                        return  # candidate stored; downstream execution picks it up
                    except Exception as spread_exc:
                        logger.info(
                            "[index_reaction] Corridor fallback spread also failed %s "
                            "side=%s plan_bias=%s: %s",
                            symbol,
                            fallback_side,
                            plan.directional_bias,
                            spread_exc,
                        )
            self._last_corridor_candidate_by_symbol.pop(symbol, None)
            return

        self._last_corridor_candidate_by_symbol[symbol] = candidate
        short_put = next((leg for leg in candidate.legs if leg.leg_id == "short_put"), None)
        short_call = next((leg for leg in candidate.legs if leg.leg_id == "short_call"), None)
        logger.info(
            "[index_reaction] Iron corridor candidate %s exec=%s bias=%s range=%.2f-%.2f "
            "short_put=%.2f short_call=%.2f credit=%.2f width=%.2f gamma=%s confidence=%.2f reasons=%s",
            symbol,
            candidate.symbol,
            plan.directional_bias,
            plan.lower_bound,
            plan.upper_bound,
            float(short_put.strike) if short_put is not None else 0.0,
            float(short_call.strike) if short_call is not None else 0.0,
            candidate.entry_net_credit,
            candidate.width_points,
            plan.gamma_regime,
            plan.confidence,
            candidate.reason_codes,
        )

        # Telemetry: log every predictor evaluation that reached candidate
        # construction. Frozen schema CSV — operator audits prediction
        # accuracy here before flipping `predictor_pivot_enabled`.
        if (
            bool(self.config.direction_predictor_telemetry_enabled)
            and predictor_decision is not None
            and predictor_inputs is not None
        ):
            try:
                # Map candidate's strategy enum to a human label
                from engines.zero_dte.models import StrategyType

                if candidate.strategy == StrategyType.PUT_CREDIT_SPREAD_0DTE:
                    selected = "bull_put_spread"
                elif candidate.strategy == StrategyType.CALL_CREDIT_SPREAD_0DTE:
                    selected = "bear_call_spread"
                else:
                    selected = "iron_corridor"
                append_predictor_telemetry_row(
                    path=str(self.config.direction_predictor_telemetry_path),
                    ts=now_utc,
                    symbol=symbol,
                    spot_price=price,
                    inputs=predictor_inputs,
                    decision=predictor_decision,
                    selected_strategy=selected,
                    router_admitted=spread_route is not None,
                )
            except Exception as exc:
                logger.warning(
                    "[index_reaction] Predictor telemetry skipped for %s: %s",
                    symbol,
                    exc,
                )

    def _reset_daily_state_if_needed(self, now_utc: datetime) -> None:
        trading_day = market_clock.to_et(now_utc).date()
        if self._state_trading_day == trading_day:
            return
        self._state_trading_day = trading_day
        self._entered_symbols.clear()
        self._entered_trade_count = 0
        self._count_hydrated_for_day = False
        self._completed_premarket_snapshot_slots.clear()
        self._completed_intraday_snapshot_slots.clear()
        self._last_intraday_alert_at.clear()
        self._last_no_trade_signature.clear()
        self._last_gamma_warning_signature.clear()
        self._last_gamma_refresh_attempt_at = None
        self._corridor_stopped_out_symbols.clear()
        self._discard_persisted_stop_lockout()
        self._last_corridor_plan_by_symbol.clear()
        self._last_corridor_candidate_by_symbol.clear()
        self._directional_reentry_cooldown_until.clear()
        self._predictor_pivot_count_by_symbol.clear()
        # Clear the per-account kill switch's in-memory state on day rollover —
        # the daily loss cap is by definition a per-day measure, so a breach
        # yesterday must not lock out entries today. The next evaluate() call
        # will pull fresh broker P&L (which the broker resets at session open
        # for portfolio_history period=1D) and recompute against the cap.
        self._kill_switch.reset_state()

    async def _hydrate_entered_trade_count_if_needed(self, trading_day: date) -> None:
        """Sync _entered_trade_count from DB once per trading day.

        Called at the start of run_cycle and execute_decision so that a runtime
        restart on the same day picks up the count of already-executed trades and
        does not bypass max_trades_per_day.

        Fails open on DB error: logs a warning and leaves the in-memory count
        unchanged (matching the pre-fix behaviour). The flag is not set on
        failure so the next cycle retries.
        """
        if self._count_hydrated_for_day:
            return
        try:
            count = await zero_dte_persistence.get_todays_trade_count(
                trading_day=trading_day,
                symbols=list(self.symbols),
            )
            traded_symbols = await zero_dte_persistence.get_todays_traded_symbols(
                trading_day=trading_day,
                symbols=list(self.symbols),
            )
            self._entered_trade_count = count
            # Merge with in-memory set so a restart mid-day doesn't lose track
            # of "already traded" — the same-day re-entry block in
            # _execute_iron_corridor_candidate depends on this set being
            # accurate. Equity-side equivalent landed in PR #30.
            self._entered_symbols.update(traded_symbols)
            self._count_hydrated_for_day = True
            logger.info(
                "[index_reaction] Hydrated entered_trade_count=%d traded_symbols=%s for %s from DB",
                self._entered_trade_count,
                sorted(traded_symbols),
                trading_day,
            )
        except Exception as exc:
            logger.warning(
                "[index_reaction] Could not hydrate entered_trade_count from DB (%s) "
                "— using in-memory value %d; will retry next cycle",
                exc,
                self._entered_trade_count,
            )

    async def _refresh_gamma_snapshot_if_needed(self, now_utc: datetime) -> bool:
        if self.config.gamma_provider != "file":
            return False
        if self._last_gamma_refresh_attempt_at is not None:
            elapsed = (now_utc - self._last_gamma_refresh_attempt_at).total_seconds()
            if elapsed < self.config.gamma_refresh_cooldown_sec:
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
        # Defense-in-depth: refuse to admit any new corridor once the 0DTE
        # timing engine has entered its force-flat window. Without this check a
        # candidate decided in the previous polling cycle (entry_end_time can
        # be configured later than force_flat_end) could be submitted seconds
        # after force-flat starts, triggering an immediate market-close round-trip.
        # Convert to UTC for the timing engine, which expects timezone-aware UTC.
        now_utc = now_et.astimezone(UTC) if now_et.tzinfo is not None else now_et
        if self._timing_engine.should_force_flat(now_utc):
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

    def _selector_thresholds(self) -> FilterThresholds:
        return FilterThresholds()

    def _rows_for_symbol(
        self,
        *,
        symbol: str,
        now_utc: datetime,
        same_day_only: bool = False,
    ) -> list[dict[str, Any]]:
        rows = load_index_flow_records(
            config=self.config,
            symbols=self._flow_source_symbols(symbol),
            newer_than=now_utc - timedelta(hours=self.config.snapshot_lookback_hours),
        )
        if not same_day_only:
            return rows

        trading_day = market_clock.to_et(now_utc).date()
        same_day_rows: list[dict[str, Any]] = []
        for row in rows:
            timestamp = row_timestamp(row)
            if timestamp is None:
                continue
            if timestamp.astimezone(ET).date() == trading_day:
                same_day_rows.append(row)
        return same_day_rows

    def _normalize_candidate_selection(
        self,
        selected: Any,
    ) -> list[OptionCandidate]:
        if selected is None:
            return []
        if isinstance(selected, tuple) and selected:
            primary = selected[0]
            if isinstance(primary, list):
                return [item for item in primary if isinstance(item, OptionCandidate)]
        if isinstance(selected, list):
            return [item for item in selected if isinstance(item, OptionCandidate)]
        if isinstance(selected, OptionCandidate):
            return [selected]
        return []

    def _expiry_bucket_matches_candidate(self, *, dte: int, expiry_bucket: str) -> float:
        bucket = str(expiry_bucket or "").strip().lower()
        if bucket in {"", "unknown", "dark_pool"}:
            return 0.5
        if bucket == "0_3d":
            if dte <= 3:
                return 1.0
            if dte <= 7:
                return 0.5
            return 0.0
        if bucket == "4_14d":
            if 4 <= dte <= 14:
                return 1.0
            if 15 <= dte <= 21:
                return 0.6
            if dte <= 3:
                return 0.3
            return 0.0
        if bucket == "15d_plus":
            if dte >= 15:
                return 1.0
            if 10 <= dte <= 14:
                return 0.5
            return 0.0
        return 0.5

    def _directional_level_weight(self, level: InterestLevel, *, option_type: str) -> float:
        directional_premium = (
            float(level.call_premium or 0.0)
            if option_type == "call"
            else float(level.put_premium or 0.0)
        )
        total_premium = max(float(level.total_premium or 0.0), 1.0)
        return directional_premium / total_premium

    def _select_flow_target_level(
        self,
        *,
        levels: tuple[InterestLevel, ...],
        option_type: str,
        price: float,
    ) -> InterestLevel | None:
        if price <= 0:
            return None

        preferred: list[tuple[float, InterestLevel]] = []
        fallback: list[tuple[float, InterestLevel]] = []
        for level in levels:
            directional_weight = self._directional_level_weight(level, option_type=option_type)
            if directional_weight <= 0.0:
                continue
            distance_pct = abs(level.level_price - price) / price
            if distance_pct > 0.05:
                continue
            score = float(level.importance_score or 0.0) * (0.55 + (0.45 * directional_weight))
            score /= 1.0 + (distance_pct * 18.0)
            if option_type == "call":
                if level.level_price >= price * 0.9975:
                    preferred.append((score * 1.1, level))
                else:
                    fallback.append((score, level))
            else:
                if level.level_price <= price * 1.0025:
                    preferred.append((score * 1.1, level))
                else:
                    fallback.append((score, level))

        ranked = preferred or fallback
        if not ranked:
            return None
        return max(ranked, key=lambda item: item[0])[1]

    def _rerank_candidates_to_flow(
        self,
        *,
        candidates: list[OptionCandidate],
        option_type: str,
        target_level: InterestLevel | None,
        price: float,
    ) -> OptionCandidate | None:
        if not candidates:
            return None
        if target_level is None or price <= 0:
            return max(candidates, key=lambda item: item.score)

        reranked: list[tuple[float, OptionCandidate]] = []
        strike_span = max(price * 0.03, 1.0)
        for candidate in candidates:
            strike_distance = abs(
                float(candidate.contract.strike or 0.0) - target_level.level_price
            )
            strike_fit = max(0.0, 1.0 - (strike_distance / strike_span))
            expiry_fit = self._expiry_bucket_matches_candidate(
                dte=int(candidate.dte or 0),
                expiry_bucket=target_level.expiry_bucket,
            )
            directional_fit = self._directional_level_weight(target_level, option_type=option_type)
            blended_score = (
                (candidate.score * 0.45)
                + (strike_fit * 0.35)
                + (expiry_fit * 0.15)
                + (directional_fit * 0.05)
            )
            reranked.append((round(blended_score, 6), candidate))
        return max(reranked, key=lambda item: item[0])[1]

    def _load_interest_levels(
        self,
        *,
        symbol: str,
        price: float,
        now_utc: datetime,
        flow_rows: list[dict[str, Any]] | None = None,
        same_day_only: bool = False,
    ) -> tuple[InterestLevel, ...]:
        rows = (
            flow_rows
            if flow_rows is not None
            else self._rows_for_symbol(symbol=symbol, now_utc=now_utc, same_day_only=same_day_only)
        )
        return build_interest_levels(
            symbol=symbol,
            flow_rows=rows,
            source_symbols=self._flow_source_symbols(symbol),
            underlying_price=price,
            as_of=now_utc,
            config=self.config,
            top_n=max(self.config.zone_top_n * 3, 6),
        )

    def _build_flow_backed_positioning(
        self,
        *,
        symbol: str,
        price: float,
        now_utc: datetime,
        flow_rows: list[dict[str, Any]],
    ) -> SessionPositioningSnapshot:
        return build_session_positioning_snapshot(
            symbol=symbol,
            flow_rows=flow_rows,
            source_symbols=self._flow_source_symbols(symbol),
            underlying_price=price,
            market_tide_rows=None,
            as_of=now_utc,
            config=self.config,
        )

    def _directional_flow_is_supported(
        self,
        *,
        positioning: SessionPositioningSnapshot,
        option_type: str,
    ) -> bool:
        bullish_score = max(float(positioning.bullish_flow_score or 0.0), 0.0)
        bearish_score = max(float(positioning.bearish_flow_score or 0.0), 0.0)
        bullish_count = int(positioning.bullish_flow_count or 0)
        bearish_count = int(positioning.bearish_flow_count or 0)
        if positioning.actionable_flow_count <= 0:
            return False
        if option_type == "call":
            if bullish_score <= 0.0 and bullish_count <= 0:
                return False
            if bullish_score < bearish_score:
                return False
            return bullish_score > bearish_score or bullish_count > bearish_count
        if bearish_score <= 0.0 and bearish_count <= 0:
            return False
        if bearish_score < bullish_score:
            return False
        return bearish_score > bullish_score or bearish_count > bullish_count

    def _evaluate_uw_trade_support(
        self,
        *,
        decision: IndexEntryDecision,
        price: float,
        now_utc: datetime,
    ) -> tuple[InterestLevel | None, list[str]]:
        same_day_rows = self._rows_for_symbol(
            symbol=decision.symbol,
            now_utc=now_utc,
            same_day_only=True,
        )
        if not same_day_rows:
            return None, ["uw_same_day_flow_missing"]

        same_day_positioning = self._build_flow_backed_positioning(
            symbol=decision.symbol,
            price=price,
            now_utc=now_utc,
            flow_rows=same_day_rows,
        )
        if same_day_positioning.actionable_flow_count <= 0:
            return None, ["uw_actionable_flow_missing"]
        if not self._directional_flow_is_supported(
            positioning=same_day_positioning,
            option_type=decision.option_type,
        ):
            return None, [f"uw_{decision.option_type}_bias_missing"]

        interest_levels = self._load_interest_levels(
            symbol=decision.symbol,
            price=price,
            now_utc=now_utc,
            flow_rows=same_day_rows,
        )
        target_level = self._select_flow_target_level(
            levels=interest_levels,
            option_type=decision.option_type,
            price=price,
        )
        if target_level is None:
            return None, [f"uw_{decision.option_type}_target_missing"]
        return target_level, []

    async def _select_candidate_for_decision(
        self,
        *,
        decision: IndexEntryDecision,
        price: float,
        now_utc: datetime,
        flow_target: InterestLevel | None = None,
    ) -> tuple[OptionCandidate | None, InterestLevel | None]:
        raw_candidates = await self._candidate_selector(
            broker=self._broker,
            ticker=decision.symbol,
            option_type=OptionType.CALL if decision.option_type == "call" else OptionType.PUT,
            underlying_price=price,
            setup_score=max(decision.confidence, 0.55),
            setup_reasons=[decision.reason],
            max_candidates=5,
            thresholds=self._selector_thresholds(),
        )
        candidates = self._normalize_candidate_selection(raw_candidates)
        if not candidates:
            return None, None

        target_level = flow_target
        if target_level is None:
            interest_levels = self._load_interest_levels(
                symbol=decision.symbol,
                price=price,
                now_utc=now_utc,
                same_day_only=True,
            )
            target_level = self._select_flow_target_level(
                levels=interest_levels,
                option_type=decision.option_type,
                price=price,
            )
        if target_level is None:
            return None, None
        return (
            self._rerank_candidates_to_flow(
                candidates=candidates,
                option_type=decision.option_type,
                target_level=target_level,
                price=price,
            ),
            target_level,
        )

    async def _check_strike_proximity(
        self, *, symbol: str, price: float, now_utc: datetime
    ) -> None:
        """Warn via Telegram if price is within 0.5% of a short strike. Rate-limited to once per 10 min."""
        warning_cooldown = 600  # seconds
        last = self._last_strike_warning_at.get(symbol)
        if last is not None and (now_utc - last).total_seconds() < warning_cooldown:
            return
        try:
            open_positions = await zero_dte_persistence.get_open_positions()
        except Exception:
            return
        for position_row in open_positions or []:
            if not isinstance(position_row, dict):
                continue
            if str(position_row.get("symbol") or "").upper() != symbol.upper():
                continue
            candidate_data = await zero_dte_persistence.get_candidate_for_trade(
                str(position_row.get("trade_id") or "")
            )
            legs = candidate_data.get("legs") if isinstance(candidate_data, dict) else None
            if not isinstance(legs, list):
                continue
            short_put_strike = next(
                (
                    float(leg.get("strike", 0))
                    for leg in legs
                    if isinstance(leg, dict) and leg.get("leg_id") == "short_put"
                ),
                None,
            )
            short_call_strike = next(
                (
                    float(leg.get("strike", 0))
                    for leg in legs
                    if isinstance(leg, dict) and leg.get("leg_id") == "short_call"
                ),
                None,
            )
            if short_put_strike is None or short_call_strike is None:
                continue
            threshold_pct = 0.005  # 0.5%
            put_dist_pct = (price - short_put_strike) / price
            call_dist_pct = (short_call_strike - price) / price
            breached = []
            if put_dist_pct < threshold_pct:
                breached.append(f"short put {short_put_strike:.0f} ({put_dist_pct*100:.2f}% away)")
            if call_dist_pct < threshold_pct:
                breached.append(
                    f"short call {short_call_strike:.0f} ({call_dist_pct*100:.2f}% away)"
                )
            if breached:
                self._last_strike_warning_at[symbol] = now_utc
                asyncio.create_task(
                    _tg(
                        f"STRIKE PROXIMITY WARNING  {symbol}\n"
                        f"Price: ${price:.2f}\n"
                        f"Approaching: {', '.join(breached)}\n"
                        f"Range: {short_put_strike:.0f} - {short_call_strike:.0f}"
                    )
                )

    async def _open_position_underlyings(self) -> set[str]:
        get_positions = getattr(self._broker, "get_positions", None)
        if not callable(get_positions):
            return set()
        try:
            positions = await get_positions()
        except Exception:
            return set()
        if not isinstance(positions, list):
            return set()

        underlyings: set[str] = set()
        for position in positions:
            identity = broker_identity(position)
            if identity is None:
                continue
            if int(getattr(position, "qty", 0) or 0) == 0:
                continue
            underlyings.update(self._tracked_position_aliases(str(identity.ticker or "")))
        return underlyings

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
            pd_high = float(prior_completed_bar.high)
            pd_low = float(prior_completed_bar.low)
            pd_close = float(prior_completed_bar.close)
            support_levels.append(pd_low)
            resistance_levels.append(pd_high)
            # Classic floor pivot levels — give the engine tighter intraday reference points
            pivot = (pd_high + pd_low + pd_close) / 3.0
            support_levels.append(round(2 * pivot - pd_high, 4))  # S1
            resistance_levels.append(round(2 * pivot - pd_low, 4))  # R1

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

    def _load_artifact_rows(self, now_utc: datetime) -> list[dict[str, Any]]:
        """Resilience-fallback loader: pull recent rows for configured symbols.

        Used by build_and_persist_snapshots when live UW flow returns nothing.
        Applies a recency cutoff (config.artifact_fallback_max_age_hours) so
        prior-session rows can't bleed into today's snapshot — without the
        cutoff, an empty live fetch could resurrect days-old flow as the
        current state. Returns the same dict shape live_rows uses
        (extract_ticker works on both), so callers can pass the result
        through _build_grouped_flow_rows without translation.
        """
        try:
            max_age_hours = float(
                getattr(self.config, "artifact_fallback_max_age_hours", 24.0) or 24.0
            )
            cutoff = now_utc - timedelta(hours=max_age_hours)
            return load_index_flow_records(
                config=self.config,
                symbols=index_flow_artifact_symbols(self.config),
                newer_than=cutoff,
            )
        except Exception as exc:
            logger.debug("[index_reaction] Artifact load failed: %s", exc)
            return []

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

        # Prefer live flow when available, but keep the artifact path as a
        # resilience fallback so snapshot builds do not go blind during UW API gaps.
        allowed_symbols = index_flow_artifact_symbols(self.config)
        live_rows: list[dict] = []
        try:
            raw = await self._uw_client.get_flow_alerts(
                None,
                limit=max(50, len(allowed_symbols) * 25),
                min_premium=float(self.config.min_flow_premium),
            )
            if isinstance(raw, list):
                live_rows = [r for r in raw if extract_ticker(r) in allowed_symbols]
        except Exception as exc:
            logger.warning("[index_reaction] Live flow fetch failed: %s", exc)

        # Also persist to artifact for archival / shared use.
        if live_rows:
            try:
                from services.uw_alert_artifact import (
                    build_index_flow_record,
                    persist_index_flow_records,
                )

                records = [build_index_flow_record(r) for r in live_rows]
                persist_index_flow_records(records, config=self.config, now=now_utc)
            except Exception as exc:
                logger.debug("[index_reaction] Artifact persist failed: %s", exc)

        flow_rows = live_rows
        flow_source = "live"
        # Resilience fallback: if live flow returned nothing (API gap, empty
        # response, or fetch error above), read the shared artifact. If the
        # artifact is also empty, invoke the configured hydrator exactly once
        # to backfill from the upstream source, then re-read.
        if not flow_rows:
            artifact_rows = self._load_artifact_rows(now_utc)
            if not artifact_rows:
                try:
                    await self._shared_flow_hydrator()
                except Exception as exc:
                    logger.debug("[index_reaction] Shared flow hydrator failed: %s", exc)
                else:
                    artifact_rows = self._load_artifact_rows(now_utc)
            if artifact_rows:
                flow_rows = artifact_rows
                flow_source = "artifact"
        grouped, grouped_summary = self._build_grouped_flow_rows(flow_rows=flow_rows)
        market_tide_raw = await self._uw_client.get_market_tide(interval_5m=True)
        market_tide_rows = market_tide_raw if isinstance(market_tide_raw, list) else []
        logger.info(
            "[index_reaction] UW flow source=%s rows=%s per_symbol=%s",
            flow_source,
            len(flow_rows),
            {s: sum(1 for r in flow_rows if extract_ticker(r) == s) for s in allowed_symbols},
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
            limit=_bar_fetch_limit(self.config),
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
        flow_target: InterestLevel | None = None,
        now: datetime | None = None,
        dry_run: bool | None = None,
    ) -> bool:
        current_time = now or datetime.now(UTC)
        self._reset_daily_state_if_needed(current_time)
        await self._hydrate_entered_trade_count_if_needed(market_clock.to_et(current_time).date())
        if self._entered_trade_count >= self.config.max_trades_per_day:
            return False
        if self._directional_reentry_cooldown_reason(
            symbol=decision.symbol,
            now_utc=current_time,
        ):
            return False
        if decision.symbol in self._entered_symbols:
            return False

        candidate, flow_target = await self._select_candidate_for_decision(
            decision=decision,
            price=price,
            now_utc=current_time,
            flow_target=flow_target,
        )
        return await self._execute_with_candidate(
            candidate=candidate,
            decision=decision,
            positioning=positioning,
            gamma=gamma,
            price=price,
            flow_target=flow_target,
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
        flow_target: InterestLevel | None = None,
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
        if flow_target is not None:
            signal.fingerprint.update(
                {
                    "uw_target_level": flow_target.level_price,
                    "uw_target_expiry_bucket": flow_target.expiry_bucket,
                    "uw_target_total_premium": flow_target.total_premium,
                    "uw_target_call_premium": flow_target.call_premium,
                    "uw_target_put_premium": flow_target.put_premium,
                    "uw_target_importance_score": flow_target.importance_score,
                    "uw_target_source_mix": list(flow_target.source_mix),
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
        await self._hydrate_entered_trade_count_if_needed(market_clock.to_et(now_utc).date())
        now_et = market_clock.to_et(now_utc)
        managed_symbols = await self._manage_open_corridor_positions(now_utc=now_utc)
        if managed_symbols:
            self._entered_symbols.update(managed_symbols)
        if not self._is_entry_window(now_et):
            return []
        await self._refresh_gamma_snapshot_if_needed(now_utc)

        positioning_map = await self.build_and_persist_snapshots(now=now_utc)

        stock_snapshots = await self._broker.get_snapshots(list(self.symbols))
        blocked_symbols = await self._open_position_underlyings()
        blocked_symbols.update(managed_symbols)
        self._entered_symbols.update(blocked_symbols)
        cooldown_symbols = self._symbols_in_directional_reentry_cooldown(now_utc)
        decisions: list[IndexEntryDecision] = []
        for symbol in self.symbols:
            positioning = positioning_map.get(symbol)
            snapshot = stock_snapshots.get(symbol) if isinstance(stock_snapshots, dict) else None
            if positioning is None or snapshot is None or float(snapshot.last or 0.0) <= 0:
                continue
            if symbol in blocked_symbols:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=["open_position_exists"],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=None,
                )
                await self._check_strike_proximity(
                    symbol=symbol, price=float(snapshot.last), now_utc=now_utc
                )
                continue
            # Skip before gamma/chain/candidate work — the deep
            # `_execute_iron_corridor_candidate` block would reject this
            # anyway via the same-day re-entry rule. Deep block stays as
            # defense-in-depth.
            if symbol in self._entered_symbols:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=["already_traded_today"],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=None,
                )
                continue
            cooldown_reason = self._directional_reentry_cooldown_reason(
                symbol=symbol,
                now_utc=now_utc,
            )
            if symbol in cooldown_symbols and cooldown_reason is not None:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=[cooldown_reason],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=None,
                )
                continue
            handoff_cooldown_reason = self._corridor_stop_handoff_cooldown_reason(
                symbol=symbol,
                now_utc=now_utc,
            )
            if handoff_cooldown_reason is not None:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=[handoff_cooldown_reason],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=None,
                )
                continue
            positioning = self._overlay_shared_intraday_alerts(
                symbol=symbol,
                positioning=positioning,
                price=float(snapshot.last),
                now_utc=now_utc,
            )
            bars = await self._fetch_recent_bars(symbol, now_utc)
            session_regime = classify_range_trend_regime(
                bars=bars,
                current_price=float(snapshot.last),
                lookback_bars=self.config.range_trend_lookback_bars,
                touch_tolerance_pct=self.config.range_trend_touch_tolerance_pct,
                ma_period=self.config.range_trend_ma_period,
                ma_slope_lookback_bars=self.config.range_trend_ma_slope_lookback_bars,
                ma_slope_threshold=self.config.range_trend_ma_slope_threshold,
                atr_period=self.config.range_trend_atr_period,
                atr_avg_bars=self.config.range_trend_atr_avg_bars,
                atr_compression_threshold=self.config.range_trend_atr_compression_threshold,
                breakout_threshold_pct=self.config.range_trend_breakout_threshold_pct,
            )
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
            stop_handoff = self._corridor_stop_handoff_ready(
                symbol=symbol,
                now_utc=now_utc,
                bars=bars,
            )
            corridor_policy = self._corridor_policy_for_symbol(symbol)
            if corridor_policy is not None:
                if session_regime.regime == "transition":
                    if stop_handoff is None:
                        self._log_no_trade_reasons(
                            symbol=symbol,
                            reasons=[
                                *gamma_reasons,
                                *_range_trend_regime_reason_codes(
                                    session_regime,
                                    block_reason="transition_no_trade",
                                ),
                            ],
                            price=float(snapshot.last),
                            positioning=positioning,
                            gamma=gamma,
                        )
                        continue
                if session_regime.regime == "range":
                    if stop_handoff is not None:
                        pass
                    elif range_premium_enabled_for_symbol(symbol=symbol, config=self.config):
                        try:
                            raw_chain = await self._broker.get_option_chain(symbol)
                        except Exception:
                            raw_chain = []
                        range_eval = evaluate_range_premium_trade(
                            symbol=symbol,
                            price=float(snapshot.last),
                            positioning=positioning,
                            session_regime=session_regime,
                            gamma=gamma,
                            raw_chain=raw_chain,
                            now_utc=now_utc,
                            config=self.config,
                        )
                        self._log_range_premium_evaluation(
                            symbol=symbol,
                            evaluation=range_eval,
                        )
                        if range_eval.qualified and range_eval.candidate and range_eval.plan:
                            effective_dry_run = dry_run
                            if self.config.range_premium_paper_only:
                                effective_dry_run = True
                            await self._execute_iron_corridor_candidate(
                                source_symbol=symbol,
                                candidate=range_eval.candidate,
                                plan=range_eval.plan,
                                gamma=gamma,
                                price=float(snapshot.last),
                                now_utc=now_utc,
                                dry_run=effective_dry_run,
                                positioning=positioning,
                                bars=bars,
                                session_regime=session_regime,
                            )
                        continue
                    await self._preview_iron_corridor_candidate(
                        symbol=symbol,
                        price=float(snapshot.last),
                        positioning=positioning,
                        gamma=gamma,
                        now_utc=now_utc,
                        bars=bars,
                        session_regime=session_regime,
                    )
                    corridor_candidate = self._last_corridor_candidate_by_symbol.get(symbol)
                    corridor_plan = self._last_corridor_plan_by_symbol.get(symbol)
                    if corridor_candidate is not None and corridor_plan is not None:
                        await self._execute_iron_corridor_candidate(
                            source_symbol=symbol,
                            candidate=corridor_candidate,
                            plan=corridor_plan,
                            gamma=gamma,
                            price=float(snapshot.last),
                            now_utc=now_utc,
                            dry_run=dry_run,
                            positioning=positioning,
                            bars=bars,
                            session_regime=session_regime,
                        )
                        continue
                    if stop_handoff is None:
                        self._log_no_trade_reasons(
                            symbol=symbol,
                            reasons=[
                                *gamma_reasons,
                                *_range_trend_regime_reason_codes(session_regime),
                                "corridor_no_candidate",
                            ],
                            price=float(snapshot.last),
                            positioning=positioning,
                            gamma=gamma,
                        )
                        continue
            if session_regime.regime != "trend" and stop_handoff is None:
                block_reason = (
                    "transition_no_trade"
                    if session_regime.regime == "transition"
                    else "range_blocks_momentum"
                )
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=[
                        *gamma_reasons,
                        *_range_trend_regime_reason_codes(
                            session_regime,
                            block_reason=block_reason,
                        ),
                    ],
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
                    reasons=[
                        *gamma_reasons,
                        *_range_trend_regime_reason_codes(session_regime),
                        *trigger_reasons,
                    ]
                    or ["no_trigger"],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=gamma,
                )
                continue
            if stop_handoff is not None:
                expected_option_type = "call" if stop_handoff.get("direction") == "up" else "put"
                if decision.option_type != expected_option_type:
                    self._log_no_trade_reasons(
                        symbol=symbol,
                        reasons=[
                            *gamma_reasons,
                            f"post_corridor_handoff_direction_mismatch={decision.option_type}",
                        ],
                        price=float(snapshot.last),
                        positioning=positioning,
                        gamma=gamma,
                    )
                    continue
            # Price-action fallback: skip UW trade support check when no actionable flow
            # and fallback is enabled — decision was already approved via zone break + volume.
            _is_price_action_fallback = (
                getattr(self.config, "allow_price_action_fallback", False)
                and positioning.actionable_flow_count <= 0
            )
            if _is_price_action_fallback:
                flow_target = None
                flow_reasons = []
            else:
                flow_target, flow_reasons = self._evaluate_uw_trade_support(
                    decision=decision,
                    price=float(snapshot.last),
                    now_utc=now_utc,
                )
            if flow_target is None and not _is_price_action_fallback:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=[
                        *gamma_reasons,
                        *_range_trend_regime_reason_codes(session_regime),
                        *flow_reasons,
                    ]
                    or ["uw_trade_support_missing"],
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
                flow_target=flow_target,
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
