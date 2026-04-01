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
    bars: list[BrokerBar], *, confirmation_bars: int, volume_lookback_bars: int
) -> float:
    if len(bars) < confirmation_bars + 1:
        return 0.0
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    sample = ordered[-max(volume_lookback_bars, confirmation_bars + 1) :]
    recent = sample[-confirmation_bars:]
    prior = sample[:-confirmation_bars]
    recent_avg = mean(float(bar.volume or 0) for bar in recent)
    prior_avg = mean(float(bar.volume or 0) for bar in prior) if prior else recent_avg
    if prior_avg <= 0:
        return 0.0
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


def evaluate_index_entry_trigger(
    *,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None,
    snapshot: BrokerSnapshot,
    recent_bars: list[BrokerBar],
    config: IndexReactionConfig | None = None,
) -> IndexEntryDecision | None:
    cfg = config or settings.index_reaction
    price = float(snapshot.last or 0.0)
    if price <= 0:
        return None
    current_time = (
        getattr(snapshot, "timestamp", None)
        or (max((bar.timestamp for bar in recent_bars), default=None))
        or datetime.now(UTC)
    )
    if positioning.valid_until <= current_time:
        return None
    if gamma is None and not cfg.allow_trading_without_gamma:
        return None
    if gamma is not None and gamma.regime != "trend":
        return None

    volume_ratio = _volume_ratio(
        recent_bars,
        confirmation_bars=cfg.confirmation_bars,
        volume_lookback_bars=cfg.volume_lookback_bars,
    )
    if volume_ratio < cfg.volume_confirm_multiple:
        return None

    bullish_zone = _candidate_reference_zone(
        positioning.resistance_zones, price=price, direction="up"
    )
    bearish_zone = _candidate_reference_zone(
        positioning.support_zones, price=price, direction="down"
    )
    candidates: list[IndexEntryDecision] = []

    if bullish_zone is not None and positioning.state in {"bullish_pressure", "compression"}:
        breakout_distance = max(price - bullish_zone.level, 0.0) / max(bullish_zone.level, 0.01)
        if (
            breakout_distance <= cfg.breakout_max_distance_pct
            and breakout_distance <= cfg.late_entry_block_pct
            and _momentum_confirm(
                recent_bars,
                confirmation_bars=cfg.confirmation_bars,
                reference_level=bullish_zone.level,
                direction="up",
            )
        ):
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
                            + (min(volume_ratio / cfg.volume_confirm_multiple, 2.0) * 0.10)
                            + ((gamma.confidence if gamma is not None else 0.0) * 0.10),
                        ),
                        4,
                    ),
                )
            )

    if bearish_zone is not None and positioning.state in {"bearish_pressure", "compression"}:
        breakdown_distance = max(bearish_zone.level - price, 0.0) / max(bearish_zone.level, 0.01)
        if (
            breakdown_distance <= cfg.breakout_max_distance_pct
            and breakdown_distance <= cfg.late_entry_block_pct
            and _momentum_confirm(
                recent_bars,
                confirmation_bars=cfg.confirmation_bars,
                reference_level=bearish_zone.level,
                direction="down",
            )
        ):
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
                            + (min(volume_ratio / cfg.volume_confirm_multiple, 2.0) * 0.10)
                            + ((gamma.confidence if gamma is not None else 0.0) * 0.10),
                        ),
                        4,
                    ),
                )
            )

    if not candidates:
        return None
    return max(candidates, key=lambda item: item.confidence)
