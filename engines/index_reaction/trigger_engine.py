from __future__ import annotations

from datetime import UTC, datetime
from statistics import mean

from config.settings import IndexReactionConfig, settings
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexEntryDecision,
    PriceZone,
    SessionPositioningSnapshot,
)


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
    if direction == "up":
        primary_allowed = {"bullish_pressure", "compression"}
    else:
        primary_allowed = {"bearish_pressure", "compression"}
    if positioning.state in primary_allowed:
        return True
    if not config.allow_neutral_dual_direction_in_trend:
        return False
    if positioning.state != "neutral":
        return False
    if gamma is None or gamma.regime != "trend":
        return False
    return bool(positioning.support_zones) and bool(positioning.resistance_zones)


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

    volume_ratio = _volume_ratio(
        recent_bars,
        confirmation_bars=cfg.confirmation_bars,
        volume_lookback_bars=cfg.volume_lookback_bars,
        volume_recent_bars=cfg.volume_recent_bars,
    )
    smoothed_volume_ratio = _smoothed_volume_ratio(recent_bars)
    effective_volume_ratio = max(volume_ratio, smoothed_volume_ratio)
    if effective_volume_ratio < cfg.volume_confirm_multiple:
        return None, [
            "volume_confirm_failed("
            f"one_min={volume_ratio:.2f}x, "
            f"smoothed={smoothed_volume_ratio:.2f}x, "
            f"need={cfg.volume_confirm_multiple:.2f}x)"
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
            recent_bars,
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
            recent_bars,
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
