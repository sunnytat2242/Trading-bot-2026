from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from config.settings import settings
from data.brokers.base import BrokerBase, OptionSnapshot

from .models import (
    INDEX_ETF_TICKERS,
    DirectionDecision,
    FilterThresholds,
    OptionCandidate,
    OptionType,
    ScanResult,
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
    # NOT called by engine/scan_cycle.py (the live options scan loop).
    # The live tape gate is _passes_freshness_gate() in engine/scan_cycle.py.
    # Any tape-gating logic meant to affect live trades must be added there.
    # This class is used by engines/options/orchestrator.py and live_selection.py.
    def __init__(
        self,
        broker: BrokerBase,
        *,
        thresholds: FilterThresholds | None = None,
    ) -> None:
        self._broker = broker
        self._thresholds = thresholds or FilterThresholds()

    async def scan(
        self,
        tickers: list[str],
        direction: DirectionDecision,
        *,
        max_candidates: int = 10,
    ) -> ScanResult:
        if direction.option_type is None:
            return ScanResult(
                decision=direction,
                candidates=[],
                rejected={ticker: ["market bias is neutral"] for ticker in tickers},
            )

        snapshots = await self._broker.get_snapshots(tickers)
        accepted: list[OptionCandidate] = []
        rejected: dict[str, list[str]] = defaultdict(list)
        end = datetime.now(UTC)
        start = end - timedelta(days=90)

        for ticker in tickers:
            snapshot = snapshots.get(ticker)
            if snapshot is None:
                rejected[ticker].append("missing underlying snapshot")
                continue
            if snapshot.last < self._thresholds.min_underlying_price:
                rejected[ticker].append("underlying price too low")
                continue
            min_underlying_volume = self._effective_min_underlying_volume(snapshot)
            if min_underlying_volume > 0 and snapshot.volume < min_underlying_volume:
                rejected[ticker].append("underlying volume too low")
                continue

            setup_score, setup_reasons, hv_20, atr_14 = await self._score_underlying_setup(
                ticker=ticker,
                snapshot=snapshot,
                option_type=direction.option_type,
                start=start,
                end=end,
                is_reversal=direction.is_reversal,
            )
            effective_min_score = self._thresholds.min_setup_score
            if ticker in self._INDEX_ETF_TICKERS:
                effective_min_score = round(
                    self._thresholds.min_setup_score * self._INDEX_ETF_SETUP_SCORE_MULTIPLIER, 4
                )
            if setup_score < effective_min_score:
                label = (
                    "index ETF setup is weak"
                    if ticker in self._INDEX_ETF_TICKERS
                    else "underlying setup is weak"
                )
                rejected[ticker].extend(setup_reasons or [label])
                continue

            chain = await self._broker.get_option_chain(ticker)
            contract_candidates = self._filter_chain(
                ticker=ticker,
                chain=chain,
                option_type=direction.option_type,
                underlying_price=float(snapshot.last),
                setup_score=setup_score,
                setup_reasons=setup_reasons,
                hv_20=hv_20,
                atr_14=atr_14,
                is_reversal=direction.is_reversal,
            )
            if not contract_candidates[0]:
                rejected[ticker].append(
                    self._format_contract_rejection_summary(contract_candidates[1])
                )
                continue
            accepted.extend(contract_candidates[0][:2])

        accepted.sort(key=lambda item: item.score, reverse=True)
        return ScanResult(
            decision=direction,
            candidates=accepted[:max_candidates],
            rejected=dict(rejected),
        )

    def _effective_min_underlying_volume(self, snapshot) -> int:
        source = str(getattr(snapshot, "source", "") or "").lower()
        if source.endswith(":iex"):
            return 0
        return self._thresholds.min_underlying_volume

    def _format_contract_rejection_summary(self, rejection_counts: Counter[str]) -> str:
        if not rejection_counts:
            return "no contracts passed options filters"
        top = ", ".join(f"{reason}={count}" for reason, count in rejection_counts.most_common(3))
        return f"no contracts passed options filters ({top})"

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

    # Minimum intraday move required before the tape is considered "confirmed".
    # Below this threshold the stock is too flat to gate on.
    _INTRADAY_CONFIRM_THRESHOLD = 0.005  # 0.5%

    # Index ETFs need stronger setup conviction — a directional bet on SPY/QQQ/IWM
    # is a macro call, not a stock pick.  Require 20% higher setup score than single stocks.
    # Shared constant lives in models.py so the scan-cycle freshness gate can use it too.
    _INDEX_ETF_TICKERS = INDEX_ETF_TICKERS
    _INDEX_ETF_SETUP_SCORE_MULTIPLIER = 1.20

    async def _score_underlying_setup(
        self,
        *,
        ticker: str,
        snapshot,
        option_type: OptionType,
        start: datetime,
        end: datetime,
        is_reversal: bool = False,
    ) -> tuple[float, list[str], float, float]:
        bars = await self._broker.get_bars(ticker, "1Day", start, end, limit=90)
        if len(bars) < self._thresholds.min_trend_bars:
            return 0.0, ["insufficient underlying trend history"], 0.0, 0.0

        # Tape confirmation gate.
        # Normal trades: hard-block when ticker moves against the option direction.
        # A PUT on a stock that is UP on the day is fighting the tape — the short-term
        # move contradicts the thesis and eats premium while waiting for direction.
        # This is what caused MSFT/QQQ/NVDA losses on 2026-03-23.
        #
        # Reversal trades: the tape IS intentionally opposite (that is the whole
        # point — we are fading the move). Skip the hard-block and note the conflict
        # instead so it is visible in logs and rejection summaries.
        tape_notes: list[str] = []
        last = float(getattr(snapshot, "last", 0.0) or 0.0)
        prev_close = float(getattr(snapshot, "prev_close", 0.0) or 0.0)
        if prev_close > 0:
            intraday_chg = (last / prev_close) - 1.0
            # Index ETFs use a tighter tape threshold (0.3%) because a 0.5% move in SPY/QQQ
            # is a significant macro signal, not noise.  Single stocks need 0.5% to confirm.
            tape_threshold = (
                0.003 if ticker in self._INDEX_ETF_TICKERS else self._INTRADAY_CONFIRM_THRESHOLD
            )
            if option_type == OptionType.PUT and intraday_chg > tape_threshold:
                if not is_reversal:
                    return (
                        0.0,
                        [
                            f"PUT rejected: {ticker} is up {intraday_chg:.1%} today — tape does not confirm bearish entry"
                        ],
                        0.0,
                        0.0,
                    )
                tape_notes.append(
                    f"reversal PUT: {ticker} up {intraday_chg:.1%} intraday — tape conflict intentional"
                )
            elif option_type == OptionType.CALL and intraday_chg < -tape_threshold:
                if not is_reversal:
                    return (
                        0.0,
                        [
                            f"CALL rejected: {ticker} is down {abs(intraday_chg):.1%} today — tape does not confirm bullish entry"
                        ],
                        0.0,
                        0.0,
                    )
                tape_notes.append(
                    f"reversal CALL: {ticker} down {abs(intraday_chg):.1%} intraday — tape conflict intentional"
                )

        closes = [float(bar.close) for bar in bars]
        volumes = [float(bar.volume) for bar in bars]
        last = closes[-1]
        sma_20 = sum(closes[-20:]) / 20
        sma_50 = sum(closes[-50:]) / 50
        five_day_return = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0

        # Donchian channel: prior 20 days excluding today — a genuine new-high/new-low
        # signal requires price to cross a level it hasn't seen in 20 sessions.
        # Volume confirmation (≥1.3x average) distinguishes real breaks from noise.
        prior_20_high = max(closes[-21:-1]) if len(closes) >= 22 else max(closes[-20:])
        prior_20_low = min(closes[-21:-1]) if len(closes) >= 22 else min(closes[-20:])
        vol_20_avg = sum(volumes[-21:-1]) / 20 if len(volumes) >= 22 else sum(volumes[-20:]) / 20
        vol_surge = volumes[-1] / vol_20_avg if vol_20_avg > 0 else 1.0

        score = 0.0
        reasons: list[str] = tape_notes

        if option_type == OptionType.CALL:
            if last > sma_20:
                score += 0.35
                reasons.append("underlying is above the 20-day trend")
            else:
                reasons.append("underlying is below the 20-day trend")
            if sma_20 > sma_50:
                score += 0.25
                reasons.append("20-day trend is above the 50-day trend")
            else:
                reasons.append("20-day trend is not above the 50-day trend")
            if five_day_return > 0.02:
                score += 0.25
                reasons.append("underlying gained over the last week")
            else:
                reasons.append("underlying lacks positive 5-day momentum")
            if last > prior_20_high and vol_surge >= 1.3:
                score += 0.15
                reasons.append(f"confirmed breakout above 20-day high ({vol_surge:.1f}x volume)")
            elif last > prior_20_high:
                score += 0.08
                reasons.append("price broke 20-day high (volume not elevated)")
            else:
                reasons.append("price has not broken out of 20-day range")
        else:
            if last < sma_20:
                score += 0.35
                reasons.append("underlying is below the 20-day trend")
            else:
                reasons.append("underlying is above the 20-day trend")
            if sma_20 < sma_50:
                score += 0.25
                reasons.append("20-day trend is below the 50-day trend")
            else:
                reasons.append("20-day trend is not below the 50-day trend")
            if five_day_return < -0.02:
                score += 0.25
                reasons.append("underlying lost over the last week")
            else:
                reasons.append("underlying lacks negative 5-day momentum")
            if last < prior_20_low and vol_surge >= 1.3:
                score += 0.15
                reasons.append(f"confirmed breakdown below 20-day low ({vol_surge:.1f}x volume)")
            elif last < prior_20_low:
                score += 0.08
                reasons.append("price broke 20-day low (volume not elevated)")
            else:
                reasons.append("price has not broken down from 20-day range")

        intraday_score, intraday_reasons = self._score_intraday_setup(
            snapshot=snapshot, option_type=option_type
        )
        score += intraday_score
        reasons.extend(intraday_reasons)

        # 20-day historical volatility (annualised) — used by _filter_chain
        # to reject contracts where IV is elevated relative to recent realised vol.
        hv_20 = compute_hv(closes, window=20)
        atr_14 = _average_true_range_from_bars(bars, lookback=settings.option_ev.atr_lookback)

        return round(score, 4), reasons, hv_20, atr_14

    def _score_intraday_setup(
        self,
        *,
        snapshot,
        option_type: OptionType,
    ) -> tuple[float, list[str]]:
        score = 0.0
        reasons: list[str] = []

        last = float(getattr(snapshot, "last", 0.0) or 0.0)
        prev_close = float(getattr(snapshot, "prev_close", 0.0) or 0.0)
        day_open = float(getattr(snapshot, "day_open", 0.0) or 0.0)
        day_high = float(getattr(snapshot, "day_high", 0.0) or 0.0)
        day_low = float(getattr(snapshot, "day_low", 0.0) or 0.0)

        if prev_close > 0:
            intraday_change = (last / prev_close) - 1.0
            if option_type == OptionType.CALL:
                if intraday_change >= 0.015:
                    score += 0.25
                    reasons.append("underlying is up strongly versus prior close")
                elif intraday_change >= 0.005:
                    score += 0.15
                    reasons.append("underlying is up versus prior close")
            else:
                if intraday_change <= -0.015:
                    score += 0.25
                    reasons.append("underlying is down strongly versus prior close")
                elif intraday_change <= -0.005:
                    score += 0.15
                    reasons.append("underlying is down versus prior close")

        if day_open > 0:
            open_change = (last / day_open) - 1.0
            if option_type == OptionType.CALL:
                if open_change >= 0.005:
                    score += 0.10
                    reasons.append("underlying is above today's open")
            else:
                if open_change <= -0.005:
                    score += 0.10
                    reasons.append("underlying is below today's open")

        if day_high > day_low:
            range_location = (last - day_low) / (day_high - day_low)
            if option_type == OptionType.CALL:
                if range_location >= 0.75:
                    score += 0.10
                    reasons.append("price is pressing today's highs")
            else:
                if range_location <= 0.25:
                    score += 0.10
                    reasons.append("price is pressing today's lows")

        return score, reasons
