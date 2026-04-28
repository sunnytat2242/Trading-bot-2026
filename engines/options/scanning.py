"""Options scan-time helpers (HV, ATR, setup-type inference, EV economics).

Strategy-audit C3+H1 (2026-04-28) cleaned up parallel-engine duplication:

- The `ScanFilterEngine.scan()` public entry point + its `_score_underlying_setup`
  / `_score_intraday_setup` Donchian-on-closes scoring were unreachable in
  production — `engine/scan_cycle.py` (the live options scan loop) implements
  its own scoring inline + freshness gate, and `OptionsOrchestrator.build_scan`
  (the only caller of `ScanFilterEngine.scan`) was itself never invoked from
  any production code path.
- The dead `scan` / `_score_underlying_setup` / `_score_intraday_setup` were
  also where the audit's H1 "Donchian on closes (instead of highs/lows)" lived;
  deleting them removes that code-trap completely.
- What remained reachable: `ScanFilterEngine._filter_chain`, called via
  `engines/options/live_selection.py:select_top_option_candidates` from the
  index-reaction engine. The class shell + `_filter_chain` and every helper
  that `_filter_chain` consumes (`_clamp01`, `_estimate_term_structure_penalty`,
  `_estimate_dte_preference_penalty`, `blend_option_candidate_score`,
  `compute_option_economics_metrics`, `veto_reason_for_option_economics`,
  `infer_option_setup_type`, `resolve_setup_preferred_dte_window`) all stay.

The Donchian channel logic referenced in CLAUDE.md now lives only in two
places, both of which use `highs[-21:-1]` / `lows[-21:-1]` (the correct
definition):

1. `engine/scan_cycle.py:_passes_freshness_gate` (live entry gating).
2. `features/technical.py` (ML feature computation).
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime

from config.settings import settings
from data.brokers.base import BrokerBase, OptionSnapshot

from .models import (
    FilterThresholds,
    OptionCandidate,
    OptionType,
)


def compute_hv(closes: list[float], *, window: int = 20) -> float:
    """Return annualised historical volatility from the last `window` daily closes.

    Uses log returns.  Returns 0.0 if there is insufficient data.
    """
    if len(closes) < window + 1:
        return 0.0
    sample = closes[-(window + 1) :]
    log_returns = [math.log(sample[i] / sample[i - 1]) for i in range(1, len(sample))]
    n = len(log_returns)
    mean = sum(log_returns) / n
    variance = sum((r - mean) ** 2 for r in log_returns) / (n - 1)
    return math.sqrt(variance * 252)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _average_true_range_from_bars(bars: list, *, lookback: int) -> float:
    if not bars:
        return 0.0
    ordered = sorted(
        bars,
        key=lambda bar: getattr(bar, "timestamp", getattr(bar, "bar_time", datetime.min)),
    )
    recent = ordered[-lookback:]
    if not recent:
        return 0.0

    prev_close: float | None = None
    true_ranges: list[float] = []
    for bar in recent:
        high = float(getattr(bar, "high", 0.0) or 0.0)
        low = float(getattr(bar, "low", 0.0) or 0.0)
        close = float(getattr(bar, "close", 0.0) or 0.0)
        if prev_close is None:
            tr = max(0.0, high - low)
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        true_ranges.append(max(tr, 0.0))
        prev_close = close
    return sum(true_ranges) / len(true_ranges) if true_ranges else 0.0


def estimate_first_target_move(
    *,
    underlying_price: float,
    atr_14: float | None = None,
    bars: list | None = None,
) -> float:
    """Estimate the first meaningful underlying move available to the trade."""
    cfg = settings.option_ev
    atr_proxy = float(atr_14 or 0.0)
    if atr_proxy <= 0.0 and bars is not None:
        atr_proxy = _average_true_range_from_bars(bars, lookback=cfg.atr_lookback)
    move_floor = max(float(underlying_price or 0.0), 0.0) * cfg.min_expected_move_pct
    estimated_move = max(atr_proxy * cfg.first_target_atr_multiple, move_floor)
    return max(estimated_move, 0.01)


def infer_option_setup_type(
    *,
    is_reversal: bool = False,
    bars_since_event: int | None = None,
    break_distance_pct: float | None = None,
    setup_reasons: list[str] | None = None,
) -> str:
    """Infer a lightweight option setup bucket from existing signal context."""
    cfg = settings.option_ev
    if is_reversal:
        return "reversal"

    if bars_since_event is not None:
        try:
            bse = int(bars_since_event)
        except (TypeError, ValueError):
            bse = -1
        break_distance = abs(float(break_distance_pct or 0.0))
        if (
            bse >= 0
            and bse <= cfg.setup_impulse_max_bars_since_event
            and break_distance >= cfg.setup_impulse_min_break_distance_pct
        ):
            return "impulse"
        if bse >= 0:
            return "continuation"

    normalized_reasons = [str(reason or "").lower() for reason in (setup_reasons or [])]
    if any(
        ("confirmed breakout" in reason) or ("confirmed breakdown" in reason)
        for reason in normalized_reasons
    ):
        return "impulse"
    return "continuation"


def resolve_setup_preferred_dte_window(
    setup_type: str,
    *,
    min_dte: int,
    max_dte: int,
    preferred_min: int | None = None,
    preferred_max: int | None = None,
) -> tuple[int, int]:
    """Return the preferred DTE window for a setup without changing hard DTE bounds."""
    cfg = settings.option_ev
    min_dte = max(int(min_dte or 0), 0)
    max_dte = max(int(max_dte or min_dte), min_dte)

    if preferred_min is None or preferred_max is None:
        midpoint = max(min_dte, round((min_dte + max_dte) / 2))
        preferred_min = max(min_dte, midpoint - 3)
        preferred_max = min(max_dte, midpoint + 3)
    else:
        preferred_min = max(min_dte, min(int(preferred_min), max_dte))
        preferred_max = max(preferred_min, min(int(preferred_max), max_dte))

    normalized_setup = str(setup_type or "continuation").lower()
    if normalized_setup == "reversal":
        pref_min = max(min_dte, min(cfg.reversal_preferred_dte_min, max_dte))
        pref_max = max(pref_min, min(cfg.reversal_preferred_dte_max, max_dte))
        return pref_min, pref_max

    if normalized_setup == "impulse":
        shift = max(int(cfg.impulse_preferred_dte_shift_days), 0)
        pref_min = max(min_dte, preferred_min - shift)
        pref_max = max(pref_min, min(max_dte, preferred_max - shift))
        return pref_min, pref_max

    shift = max(int(cfg.continuation_preferred_dte_shift_days), 0)
    pref_min = max(min_dte, min(max_dte, preferred_min + shift))
    pref_max = max(pref_min, min(max_dte, preferred_max + shift))
    return pref_min, pref_max


def _estimate_dte_preference_penalty(
    *,
    dte: int,
    preferred_min: int,
    preferred_max: int,
) -> float:
    cfg = settings.option_ev
    dte = max(int(dte or 0), 0)
    preferred_min = max(int(preferred_min or 0), 0)
    preferred_max = max(int(preferred_max or preferred_min), preferred_min)

    if preferred_min <= dte <= preferred_max:
        return 0.0
    distance = (preferred_min - dte) if dte < preferred_min else (dte - preferred_max)
    return max(0.0, float(distance) / cfg.dte_preference_bad)


def _estimate_term_structure_penalty(
    *,
    current_snapshot: OptionSnapshot,
    peer_snapshots: list[OptionSnapshot],
    underlying_price: float,
) -> float:
    cfg = settings.option_ev
    current_iv = float(current_snapshot.iv or 0.0)
    if current_iv <= 0.0 or underlying_price <= 0.0:
        return 0.0

    current_expiry = current_snapshot.contract.expiry
    current_strike = float(current_snapshot.contract.strike or 0.0)
    max_strike_gap = underlying_price * cfg.term_structure_strike_band_pct
    later_ivs = [
        float(snapshot.iv or 0.0)
        for snapshot in peer_snapshots
        if snapshot.contract.expiry > current_expiry
        and abs(float(snapshot.contract.strike or 0.0) - current_strike) <= max_strike_gap
        and float(snapshot.iv or 0.0) > 0.0
    ]
    if not later_ivs:
        return 0.0
    later_iv = min(later_ivs)
    if later_iv <= 0.0:
        return 0.0
    return max(0.0, (current_iv / later_iv) - 1.0 - cfg.term_structure_grace_ratio)


def compute_option_economics_metrics(
    *,
    ask: float,
    bid: float,
    dte: int,
    implied_vol: float,
    hv_20: float,
    delta: float,
    gamma: float = 0.0,
    theta: float = 0.0,
    underlying_price: float,
    atr_14: float | None = None,
    bars: list | None = None,
    term_structure_penalty: float = 0.0,
    dte_preference_penalty: float = 0.0,
) -> dict[str, float]:
    """Compute lightweight option-economics metrics used for ranking and vetoing."""
    cfg = settings.option_ev
    ask = max(float(ask or 0.0), 0.0)
    bid = max(float(bid or 0.0), 0.0)
    dte = max(int(dte or 0), 1)
    delta_abs = abs(float(delta or 0.0))
    gamma_abs = abs(float(gamma or 0.0))
    theta_abs = abs(float(theta or 0.0))
    implied_vol = max(float(implied_vol or 0.0), 0.0)
    hv_20 = max(float(hv_20 or 0.0), 0.0)

    expected_underlying_move = estimate_first_target_move(
        underlying_price=underlying_price,
        atr_14=atr_14,
        bars=bars,
    )
    theta_burden = ask / max(dte, 1)
    spread_tax = max(ask - bid, 0.0) / max(ask, 0.01)
    iv_richness_soft_penalty = (
        max(0.0, implied_vol / max(hv_20, 0.0001) - 1.0)
        if implied_vol > 0.0 and hv_20 > 0.0
        else 0.0
    )
    delta_move_value = expected_underlying_move * max(delta_abs, cfg.min_delta_for_move_value)
    premium_to_move_ratio = ask / max(delta_move_value, 0.01)

    hold_days = (
        cfg.theta_hold_days_short_dte
        if dte <= cfg.short_dte_threshold
        else cfg.theta_hold_days_long_dte
    )
    expected_gain = (
        (delta_abs * expected_underlying_move) + (0.5 * gamma_abs * expected_underlying_move**2)
    ) * 100.0
    spread_cost = max(ask - bid, 0.0) * 100.0
    theta_decay = theta_abs * hold_days * 100.0
    iv_richness_penalty_dollars = (
        ask * 100.0 * iv_richness_soft_penalty * cfg.iv_richness_penalty_weight
    )
    ev_proxy = expected_gain - spread_cost - theta_decay - iv_richness_penalty_dollars
    premium_dollars = ask * 100.0
    ev_proxy_ratio = ev_proxy / premium_dollars if premium_dollars > 0 else 0.0

    return {
        "expected_underlying_move": expected_underlying_move,
        "theta_burden": theta_burden,
        "spread_tax": spread_tax,
        "iv_richness_soft_penalty": iv_richness_soft_penalty,
        "premium_to_move_ratio": premium_to_move_ratio,
        "term_structure_penalty": max(float(term_structure_penalty or 0.0), 0.0),
        "dte_preference_penalty": max(float(dte_preference_penalty or 0.0), 0.0),
        "expected_option_gain_dollars": expected_gain,
        "spread_cost_dollars": spread_cost,
        "theta_decay_dollars": theta_decay,
        "iv_richness_penalty_dollars": iv_richness_penalty_dollars,
        "ev_proxy": ev_proxy,
        "ev_proxy_ratio": ev_proxy_ratio,
    }


def blend_option_candidate_score(
    *,
    base_score: float,
    metrics: dict[str, float],
) -> float:
    """Blend setup/liquidity score with option economics for final ranking."""
    cfg = settings.option_ev
    theta_score = 1.0 - _clamp01(metrics["theta_burden"] / cfg.theta_burden_bad)
    spread_score = 1.0 - _clamp01(metrics["spread_tax"] / cfg.spread_tax_bad)
    iv_score = 1.0 - _clamp01(metrics["iv_richness_soft_penalty"] / cfg.iv_richness_bad)
    move_score = 1.0 - _clamp01(metrics["premium_to_move_ratio"] / cfg.premium_to_move_bad)
    term_score = 1.0 - _clamp01(
        metrics.get("term_structure_penalty", 0.0) / cfg.term_structure_penalty_bad
    )
    dte_score = 1.0 - _clamp01(metrics.get("dte_preference_penalty", 0.0) / cfg.dte_preference_bad)

    component_weight_sum = (
        cfg.ranking_theta_weight
        + cfg.ranking_spread_weight
        + cfg.ranking_iv_weight
        + cfg.ranking_move_weight
        + cfg.ranking_term_structure_weight
        + cfg.ranking_dte_preference_weight
    )
    economics_score = (
        (cfg.ranking_theta_weight * theta_score)
        + (cfg.ranking_spread_weight * spread_score)
        + (cfg.ranking_iv_weight * iv_score)
        + (cfg.ranking_move_weight * move_score)
        + (cfg.ranking_term_structure_weight * term_score)
        + (cfg.ranking_dte_preference_weight * dte_score)
    ) / component_weight_sum

    base_weight = cfg.ranking_base_score_weight
    economics_weight = 1.0 - base_weight
    return round((base_weight * max(base_score, 0.0)) + (economics_weight * economics_score), 4)


def veto_reason_for_option_economics(metrics: dict[str, float]) -> str | None:
    """Return a human-readable veto reason when the EV proxy is too weak."""
    cfg = settings.option_ev
    ev_proxy = float(metrics.get("ev_proxy", 0.0) or 0.0)
    ev_proxy_ratio = float(metrics.get("ev_proxy_ratio", 0.0) or 0.0)
    if ev_proxy < cfg.min_ev_proxy_dollars:
        return (
            f"EV proxy ${ev_proxy:.0f}/contract below ${cfg.min_ev_proxy_dollars:.0f} "
            f"(spread ${metrics.get('spread_cost_dollars', 0.0):.0f}, "
            f"theta ${metrics.get('theta_decay_dollars', 0.0):.0f}, "
            f"IV penalty ${metrics.get('iv_richness_penalty_dollars', 0.0):.0f})"
        )
    if ev_proxy_ratio < cfg.min_ev_proxy_premium_ratio:
        return f"EV proxy ratio {ev_proxy_ratio:.2f} below " f"{cfg.min_ev_proxy_premium_ratio:.2f}"
    return None


class ScanFilterEngine:
    """Options-chain filter / ranker. Live entry point is `_filter_chain`.

    Strategy-audit C3+H1 (2026-04-28): the public `scan()` method and its
    Donchian-on-closes underlying scoring (`_score_underlying_setup`,
    `_score_intraday_setup`) were unreachable in production and have been
    removed. The remaining surface is the chain-filter pipeline used by
    `engines/options/live_selection.py:select_top_option_candidates` from
    the index-reaction engine. Live underlying scoring + tape gating now
    happen exclusively in `engine/scan_cycle.py` (the main options scan
    loop) and in `_passes_freshness_gate` (the live freshness gate).
    """

    def __init__(
        self,
        broker: BrokerBase,
        *,
        thresholds: FilterThresholds | None = None,
    ) -> None:
        self._broker = broker
        self._thresholds = thresholds or FilterThresholds()

    def _filter_chain(
        self,
        *,
        ticker: str,
        chain: list[OptionSnapshot],
        option_type: OptionType,
        underlying_price: float,
        setup_score: float,
        setup_reasons: list[str],
        hv_20: float = 0.0,
        atr_14: float = 0.0,
        is_reversal: bool = False,
    ) -> tuple[list[OptionCandidate], Counter[str]]:
        accepted: list[OptionCandidate] = []
        rejection_counts: Counter[str] = Counter()
        matching_snapshots = [
            snapshot
            for snapshot in chain
            if snapshot.contract.right == ("C" if option_type == OptionType.CALL else "P")
        ]
        has_open_interest_data = any(
            snapshot.open_interest is not None for snapshot in matching_snapshots
        )
        setup_type = infer_option_setup_type(
            is_reversal=is_reversal,
            setup_reasons=setup_reasons,
        )
        preferred_dte_min, preferred_dte_max = resolve_setup_preferred_dte_window(
            setup_type,
            min_dte=self._thresholds.min_dte,
            max_dte=self._thresholds.max_dte,
        )

        for snapshot in matching_snapshots:
            contract = snapshot.contract

            dte = (contract.expiry - contract.expiry.today()).days
            if dte < self._thresholds.min_dte or dte > self._thresholds.max_dte:
                rejection_counts["dte"] += 1
                continue

            delta = abs(float(snapshot.delta or 0.0))
            if delta < self._thresholds.min_abs_delta or delta > self._thresholds.max_abs_delta:
                rejection_counts["delta"] += 1
                continue

            bid = float(snapshot.bid or 0.0)
            ask = float(snapshot.ask or 0.0)
            if bid <= 0 or ask <= 0 or ask < bid:
                rejection_counts["quote"] += 1
                continue

            mid = (bid + ask) / 2
            spread_pct = (ask - bid) / mid if mid > 0 else float("inf")
            if spread_pct > self._thresholds.max_spread_pct:
                rejection_counts["spread"] += 1
                continue

            if (
                has_open_interest_data
                and int(snapshot.open_interest or 0) < self._thresholds.min_open_interest
            ):
                rejection_counts["open_interest"] += 1
                continue
            # When the broker doesn't return OI data at all, require 5× the normal volume
            # minimum as a liquidity proxy — a contract nobody trades is just as illiquid
            # as one with zero open interest.
            effective_min_volume = (
                self._thresholds.min_volume
                if has_open_interest_data
                else self._thresholds.min_volume * 5
            )
            if int(snapshot.volume or 0) < effective_min_volume:
                rejection_counts["option_volume"] += 1
                continue
            if ask > self._thresholds.max_ask_price:
                rejection_counts["ask_price"] += 1
                continue

            # IV/HV ratio gate: expensive options (IV > HV * threshold) waste premium.
            # Only active when we have valid HV data and the threshold is set > 0.
            iv = float(snapshot.iv or 0.0)
            max_iv_hv = self._thresholds.max_iv_over_hv
            if max_iv_hv > 0 and hv_20 > 0 and iv > 0:
                if iv > hv_20 * max_iv_hv:
                    rejection_counts["iv_expensive"] += 1
                    continue

            reasons: list[str] = []
            delta_score = max(
                0.0,
                1.0 - abs(delta - self._thresholds.target_abs_delta) / 0.20,
            )
            spread_score = max(0.0, 1.0 - (spread_pct / self._thresholds.max_spread_pct))
            oi_threshold = max(1, self._thresholds.min_open_interest * 3)
            oi_score = (
                min(1.0, int(snapshot.open_interest or 0) / oi_threshold)
                if has_open_interest_data
                else 0.5
            )
            volume_score = min(1.0, int(snapshot.volume or 0) / (self._thresholds.min_volume * 3))

            base_score = round(
                (0.30 * delta_score)
                + (0.25 * spread_score)
                + (0.15 * oi_score)
                + (0.10 * volume_score)
                + (0.20 * setup_score),
                4,
            )
            term_structure_penalty = _estimate_term_structure_penalty(
                current_snapshot=snapshot,
                peer_snapshots=matching_snapshots,
                underlying_price=underlying_price,
            )
            dte_preference_penalty = _estimate_dte_preference_penalty(
                dte=dte,
                preferred_min=preferred_dte_min,
                preferred_max=preferred_dte_max,
            )
            metrics = compute_option_economics_metrics(
                ask=ask,
                bid=bid,
                dte=dte,
                implied_vol=iv,
                hv_20=hv_20,
                delta=float(snapshot.delta or 0.0),
                gamma=float(snapshot.gamma or 0.0),
                theta=float(snapshot.theta or 0.0),
                underlying_price=underlying_price,
                atr_14=atr_14,
                term_structure_penalty=term_structure_penalty,
                dte_preference_penalty=dte_preference_penalty,
            )
            score = blend_option_candidate_score(base_score=base_score, metrics=metrics)

            reasons.extend(setup_reasons[:2])
            reasons.append(f"delta {delta:.2f} in target zone")
            reasons.append(f"spread {spread_pct:.1%} is tradable")
            reasons.append(
                "economics "
                f"theta={metrics['theta_burden']:.2f} "
                f"spread_tax={metrics['spread_tax']:.1%} "
                f"premium/move={metrics['premium_to_move_ratio']:.2f}"
            )
            reasons.append(
                f"setup={setup_type} prefers {preferred_dte_min}-{preferred_dte_max} DTE"
            )
            if has_open_interest_data:
                reasons.append("open interest and volume are healthy")
            else:
                reasons.append("option volume is healthy; open interest unavailable from feed")

            accepted.append(
                OptionCandidate(
                    ticker=ticker,
                    contract=contract,
                    snapshot=snapshot,
                    underlying_price=underlying_price,
                    score=score,
                    reasons=reasons,
                    metrics=metrics,
                )
            )

        accepted.sort(key=lambda item: item.score, reverse=True)
        return accepted, rejection_counts
