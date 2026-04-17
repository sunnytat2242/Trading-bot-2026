from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from statistics import mean, median
from zoneinfo import ZoneInfo

from config.settings import IndexReactionConfig, settings
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexEntryDecision,
    PriceZone,
    SessionPositioningSnapshot,
)

ET = ZoneInfo("America/New_York")


def _candidate_reference_zone(
    zones: tuple[PriceZone, ...],
    *,
    price: float,
    direction: str,
) -> PriceZone | None:
    if not zones:
        return None
    if direction == "up":
        crossed = [zone for zone in zones if zone.level <= price]
        if crossed:
            return max(crossed, key=lambda zone: zone.level)
    else:
        crossed = [zone for zone in zones if zone.level >= price]
        if crossed:
            return min(crossed, key=lambda zone: zone.level)
    return min(zones, key=lambda zone: abs(zone.level - price))


def _volume_ratio(
    bars: list[BrokerBar],
    *,
    confirmation_bars: int,
    volume_lookback_bars: int,
    volume_recent_bars: int,
) -> float:
    if len(bars) < confirmation_bars + 1:
        return 0.0
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    sample = ordered[-max(volume_lookback_bars, confirmation_bars + 1) :]
    recent_count = min(max(volume_recent_bars, confirmation_bars), len(sample) - 1)
    recent = sample[-recent_count:]
    prior = sample[:-recent_count]
    if len(prior) < 1:
        return 0.0
    recent_avg = mean(float(bar.volume or 0) for bar in recent)
    prior_avg = mean(float(bar.volume or 0) for bar in prior) if prior else recent_avg
    if prior_avg <= 0:
        return 0.0
    return recent_avg / prior_avg


def _smoothed_volume_ratio(
    bars: list[BrokerBar],
    *,
    recent_block_bars: int = 5,
    prior_block_bars: int = 5,
) -> float:
    required = recent_block_bars + prior_block_bars
    if len(bars) < required:
        return 0.0
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    sample = ordered[-required:]
    prior = sample[:prior_block_bars]
    recent = sample[prior_block_bars:]
    prior_avg = mean(float(bar.volume or 0) for bar in prior)
    if prior_avg <= 0:
        return 0.0
    recent_avg = mean(float(bar.volume or 0) for bar in recent)
    return recent_avg / prior_avg


def _intraday_volume_multiplier(timestamp: datetime) -> float:
    ts_et = timestamp.astimezone(ET)
    if ts_et.time() < time(9, 30) or ts_et.time() >= time(16, 0):
        return 1.0
    minutes_since_open = ((ts_et.hour * 60) + ts_et.minute) - ((9 * 60) + 30)
    session_progress = min(max(minutes_since_open / 390.0, 0.0), 1.0)
    edge_strength = abs(session_progress - 0.5) / 0.5
    return 0.72 + (0.58 * (edge_strength**1.35))


def _time_of_day_normalized_volume_ratio(
    bars: list[BrokerBar],
    *,
    confirmation_bars: int,
    volume_lookback_bars: int,
    volume_recent_bars: int,
) -> float:
    if len(bars) < confirmation_bars + 2:
        return 0.0
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    sample = ordered[-max(volume_lookback_bars, confirmation_bars + 2) :]
    recent_count = min(max(volume_recent_bars, confirmation_bars), len(sample) - 1)
    recent = sample[-recent_count:]
    prior = sample[:-recent_count]
    if len(prior) < 2:
        return 0.0

    def _normalized_volume(bar: BrokerBar) -> float:
        return float(bar.volume or 0) / max(_intraday_volume_multiplier(bar.timestamp), 0.1)

    recent_values = [_normalized_volume(bar) for bar in recent if float(bar.volume or 0) > 0]
    prior_values = sorted(_normalized_volume(bar) for bar in prior if float(bar.volume or 0) > 0)
    if not recent_values or not prior_values:
        return 0.0

    if len(prior_values) >= 5:
        trimmed = prior_values[1:-1]
        prior_baseline = mean(trimmed) if trimmed else mean(prior_values)
    else:
        prior_baseline = median(prior_values)
    if prior_baseline <= 0:
        return 0.0
    return mean(recent_values) / prior_baseline


def _bar_interval_minutes(timeframe: str) -> int:
    normalized = str(timeframe or "").strip().lower()
    digits = "".join(ch for ch in normalized if ch.isdigit())
    value = int(digits) if digits else 1
    if "hour" in normalized:
        return value * 60
    return value


def _filter_fresh_session_bars(
    bars: list[BrokerBar],
    *,
    current_time: datetime,
    config: IndexReactionConfig,
) -> tuple[list[BrokerBar], list[str]]:
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    if not ordered:
        return [], ["bar_data_missing"]

    current_et = current_time.astimezone(ET)
    session_date = current_et.date()
    entry_hour, entry_minute = (int(part) for part in config.entry_start_time.split(":", 1))
    session_floor_et = datetime.combine(
        session_date,
        max(time(9, 30), time(entry_hour, entry_minute)),
        tzinfo=ET,
    )
    lower_bound = max(
        current_time - timedelta(minutes=config.bar_lookback_minutes),
        session_floor_et.astimezone(UTC),
    )
    filtered = [
        bar
        for bar in ordered
        if lower_bound <= bar.timestamp <= current_time
        and bar.timestamp.astimezone(ET).date() == session_date
        and time(9, 30) <= bar.timestamp.astimezone(ET).time() < time(16, 0)
    ]
    if not filtered:
        return [], ["bar_data_missing"]

    interval_minutes = _bar_interval_minutes(config.bar_timeframe)
    latest_bar = filtered[-1]
    max_age = timedelta(minutes=max(interval_minutes * 2, 2))
    if current_time - latest_bar.timestamp > max_age:
        age_minutes = (current_time - latest_bar.timestamp).total_seconds() / 60.0
        return filtered, [f"bar_data_stale={age_minutes:.1f}m"]
    return filtered, []


def _momentum_confirm(
    bars: list[BrokerBar],
    *,
    confirmation_bars: int,
    reference_level: float,
    direction: str,
) -> bool:
    if len(bars) < confirmation_bars:
        return False
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    recent = ordered[-confirmation_bars:]
    closes = [float(bar.close or 0.0) for bar in recent]
    if direction == "up":
        return all(close > reference_level for close in closes) and closes == sorted(closes)
    return all(close < reference_level for close in closes) and closes == sorted(
        closes, reverse=True
    )


def _state_allows_direction(
    *,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None,
    direction: str,
    config: IndexReactionConfig,
) -> bool:
    bullish_score = max(float(positioning.bullish_flow_score or 0.0), 0.0)
    bearish_score = max(float(positioning.bearish_flow_score or 0.0), 0.0)
    bullish_count = int(positioning.bullish_flow_count or 0)
    bearish_count = int(positioning.bearish_flow_count or 0)

    def _has_actionable_directional_flow(target_direction: str) -> bool:
        if positioning.actionable_flow_count <= 0:
            return False
        if target_direction == "up":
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

    # Price-action fallback: when there is no ACTIONABLE UW flow (context_only / likely_closing
    # rows don't count), allow the break if gamma=trend and zones exist.
    # source_flow_count may be non-zero (context_only rows) — what matters is whether any row
    # is actionable. Volume confirmation and momentum still required by the caller.
    is_flow_absent = positioning.actionable_flow_count <= 0
    if (
        is_flow_absent
        and getattr(config, "allow_price_action_fallback", False)
        and gamma is not None
        and gamma.regime == "trend"
        and bool(positioning.support_zones)
        and bool(positioning.resistance_zones)
    ):
        # Direction determined by which zone price is breaking through (evaluated by caller).
        # Both directions unlocked — momentum_confirm in the caller enforces the actual direction.
        return True

    if direction == "up":
        if positioning.state == "bullish_pressure":
            return _has_actionable_directional_flow("up")
        if positioning.state == "compression":
            return _has_actionable_directional_flow("up")
    else:
        if positioning.state == "bearish_pressure":
            return _has_actionable_directional_flow("down")
        if positioning.state == "compression":
            return _has_actionable_directional_flow("down")
    if not config.allow_neutral_dual_direction_in_trend:
        return False
    if positioning.state != "neutral":
        return False
    if gamma is None or gamma.regime != "trend":
        return False
    return (
        bool(positioning.support_zones)
        and bool(positioning.resistance_zones)
        and _has_actionable_directional_flow(direction)
    )


def evaluate_index_entry_trigger(
    *,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None,
    snapshot: BrokerSnapshot,
    recent_bars: list[BrokerBar],
    config: IndexReactionConfig | None = None,
) -> IndexEntryDecision | None:
    decision, _ = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=recent_bars,
        config=config,
    )
    return decision


def explain_index_entry_trigger(
    *,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None,
    snapshot: BrokerSnapshot,
    recent_bars: list[BrokerBar],
    config: IndexReactionConfig | None = None,
) -> tuple[IndexEntryDecision | None, list[str]]:
    cfg = config or settings.index_reaction
    price = float(snapshot.last or 0.0)
    if price <= 0:
        return None, ["invalid_price"]
    current_time = (
        getattr(snapshot, "timestamp", None)
        or (max((bar.timestamp for bar in recent_bars), default=None))
        or datetime.now(UTC)
    )
    if positioning.valid_until <= current_time:
        return None, ["snapshot_expired"]
    if gamma is None and not cfg.allow_trading_without_gamma:
        return None, ["gamma_missing"]
    if gamma is not None and gamma.regime != "trend":
        return None, [f"gamma_regime={gamma.regime}"]

    filtered_bars, freshness_reasons = _filter_fresh_session_bars(
        recent_bars,
        current_time=current_time,
        config=cfg,
    )
    if freshness_reasons:
        return None, freshness_reasons

    volume_ratio = _volume_ratio(
        filtered_bars,
        confirmation_bars=cfg.confirmation_bars,
        volume_lookback_bars=cfg.volume_lookback_bars,
        volume_recent_bars=cfg.volume_recent_bars,
    )
    smoothed_volume_ratio = _smoothed_volume_ratio(filtered_bars)
    time_of_day_volume_ratio = _time_of_day_normalized_volume_ratio(
        filtered_bars,
        confirmation_bars=cfg.confirmation_bars,
        volume_lookback_bars=cfg.volume_lookback_bars,
        volume_recent_bars=cfg.volume_recent_bars,
    )
    effective_volume_ratio = max(
        volume_ratio,
        smoothed_volume_ratio,
        time_of_day_volume_ratio,
    )

    # In a crash/surge regime, the baseline bars inside the same 20-minute
    # window are themselves elevated (opening panic), making later bars look
    # subdued even when volume is 2x yesterday. Lower the threshold when price
    # has moved significantly from the session open.
    day_open = float(snapshot.day_open or 0.0)
    session_move_pct = ((price - day_open) / day_open) if day_open > 0 else 0.0
    crash_threshold = getattr(cfg, "crash_regime_drop_pct", 0.015)
    in_crash_regime = abs(session_move_pct) >= crash_threshold
    volume_multiple = (
        getattr(cfg, "crash_volume_confirm_multiple", 0.85)
        if in_crash_regime
        else cfg.volume_confirm_multiple
    )

    if effective_volume_ratio < volume_multiple:
        crash_note = f" [crash_regime={session_move_pct:+.1%}]" if in_crash_regime else ""
        return None, [
            "volume_confirm_failed("
            f"one_min={volume_ratio:.2f}x, "
            f"smoothed={smoothed_volume_ratio:.2f}x, "
            f"tod={time_of_day_volume_ratio:.2f}x, "
            f"need={volume_multiple:.2f}x{crash_note})"
        ]

    bullish_zone = _candidate_reference_zone(
        positioning.resistance_zones, price=price, direction="up"
    )
    bearish_zone = _candidate_reference_zone(
        positioning.support_zones, price=price, direction="down"
    )
    candidates: list[IndexEntryDecision] = []
    reasons: list[str] = []

    if bullish_zone is None:
        reasons.append("no_resistance_zone")
    elif not _state_allows_direction(
        positioning=positioning,
        gamma=gamma,
        direction="up",
        config=cfg,
    ):
        reasons.append(f"bullish_state_ineligible={positioning.state}")
    else:
        breakout_distance = max(price - bullish_zone.level, 0.0) / max(bullish_zone.level, 0.01)
        momentum_up = _momentum_confirm(
            filtered_bars,
            confirmation_bars=cfg.confirmation_bars,
            reference_level=bullish_zone.level,
            direction="up",
        )
        if breakout_distance > cfg.breakout_max_distance_pct:
            reasons.append(
                f"bullish_breakout_distance={breakout_distance:.2%}>{cfg.breakout_max_distance_pct:.2%}"
            )
        elif breakout_distance > cfg.late_entry_block_pct:
            reasons.append(
                f"bullish_late_entry={breakout_distance:.2%}>{cfg.late_entry_block_pct:.2%}"
            )
        elif not momentum_up:
            reasons.append(f"bullish_momentum_unconfirmed@{bullish_zone.level:.2f}")
        else:
            candidates.append(
                IndexEntryDecision(
                    symbol=positioning.symbol,
                    decision="enter",
                    reason="bullish_breakout_confirmed",
                    option_type="call",
                    reference_level=bullish_zone.level,
                    snapshot_state=positioning.state,
                    gamma_regime=gamma.regime if gamma is not None else "unavailable",
                    confidence=round(
                        min(
                            1.0,
                            0.35
                            + (positioning.confidence * 0.25)
                            + (bullish_zone.strength * 0.20)
                            + (
                                min(effective_volume_ratio / cfg.volume_confirm_multiple, 2.0)
                                * 0.10
                            )
                            + ((gamma.confidence if gamma is not None else 0.0) * 0.10),
                        ),
                        4,
                    ),
                )
            )

    if bearish_zone is None:
        reasons.append("no_support_zone")
    elif not _state_allows_direction(
        positioning=positioning,
        gamma=gamma,
        direction="down",
        config=cfg,
    ):
        reasons.append(f"bearish_state_ineligible={positioning.state}")
    else:
        breakdown_distance = max(bearish_zone.level - price, 0.0) / max(bearish_zone.level, 0.01)
        momentum_down = _momentum_confirm(
            filtered_bars,
            confirmation_bars=cfg.confirmation_bars,
            reference_level=bearish_zone.level,
            direction="down",
        )
        if breakdown_distance > cfg.breakout_max_distance_pct:
            reasons.append(
                f"bearish_breakdown_distance={breakdown_distance:.2%}>{cfg.breakout_max_distance_pct:.2%}"
            )
        elif breakdown_distance > cfg.late_entry_block_pct:
            reasons.append(
                f"bearish_late_entry={breakdown_distance:.2%}>{cfg.late_entry_block_pct:.2%}"
            )
        elif not momentum_down:
            reasons.append(f"bearish_momentum_unconfirmed@{bearish_zone.level:.2f}")
        else:
            candidates.append(
                IndexEntryDecision(
                    symbol=positioning.symbol,
                    decision="enter",
                    reason="bearish_breakdown_confirmed",
                    option_type="put",
                    reference_level=bearish_zone.level,
                    snapshot_state=positioning.state,
                    gamma_regime=gamma.regime if gamma is not None else "unavailable",
                    confidence=round(
                        min(
                            1.0,
                            0.35
                            + (positioning.confidence * 0.25)
                            + (bearish_zone.strength * 0.20)
                            + (
                                min(effective_volume_ratio / cfg.volume_confirm_multiple, 2.0)
                                * 0.10
                            )
                            + ((gamma.confidence if gamma is not None else 0.0) * 0.10),
                        ),
                        4,
                    ),
                )
            )

    if not candidates:
        return None, reasons
    return max(candidates, key=lambda item: item.confidence), reasons
