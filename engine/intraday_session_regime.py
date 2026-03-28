from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from config.settings import settings
from core.models import OptionType

_MARKET_PROXY_PREFERENCE = ("SPY", "QQQ", "IWM", "DIA")


@dataclass(frozen=True, slots=True)
class IntradaySessionRegimeSnapshot:
    label: str
    market_proxy: str
    proxy_reference: str | None
    proxy_change_pct: float | None
    proxy_vs_vwap_pct: float | None
    breadth_balance: float | None
    breadth_advancers: int
    breadth_decliners: int
    breadth_sample_size: int
    candidate_balance: float | None
    bullish_candidate_count: int
    bearish_candidate_count: int
    score: int
    signals: tuple[str, ...]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "market_proxy": self.market_proxy,
            "proxy_reference": self.proxy_reference,
            "proxy_change_pct": self.proxy_change_pct,
            "proxy_vs_vwap_pct": self.proxy_vs_vwap_pct,
            "breadth_balance": self.breadth_balance,
            "breadth_advancers": self.breadth_advancers,
            "breadth_decliners": self.breadth_decliners,
            "breadth_sample_size": self.breadth_sample_size,
            "candidate_balance": self.candidate_balance,
            "bullish_candidate_count": self.bullish_candidate_count,
            "bearish_candidate_count": self.bearish_candidate_count,
            "score": self.score,
            "signals": list(self.signals),
        }


def _safe_pct_change(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return (numerator / denominator) - 1.0


def _signal_from_threshold(
    value: float | None,
    threshold: float,
    *,
    name: str,
) -> tuple[int, str | None]:
    if value is None:
        return 0, None
    if value >= threshold:
        return 1, f"{name}=up"
    if value <= -threshold:
        return -1, f"{name}=down"
    return 0, None


def _extract_market_proxy(snapshot_rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    snapshot_map = {
        str(row.get("ticker", "")).upper(): row for row in snapshot_rows if row.get("ticker")
    }
    for ticker in _MARKET_PROXY_PREFERENCE:
        if ticker in snapshot_map:
            return ticker, snapshot_map[ticker]
    if snapshot_rows:
        first = snapshot_rows[0]
        return str(first.get("ticker", "")).upper(), first
    return "", None


def _compute_breadth_balance(
    snapshot_rows: list[dict[str, Any]],
) -> tuple[float | None, int, int, int]:
    advancers = 0
    decliners = 0
    for row in snapshot_rows:
        last = row.get("last")
        day_open = row.get("day_open")
        prev_close = row.get("prev_close")
        reference = day_open if isinstance(day_open, int | float) and day_open > 0 else prev_close
        if (
            not isinstance(last, int | float)
            or not isinstance(reference, int | float)
            or reference <= 0
        ):
            continue
        if last > reference:
            advancers += 1
        elif last < reference:
            decliners += 1
    sample_size = advancers + decliners
    if sample_size == 0:
        return None, advancers, decliners, sample_size
    return (advancers - decliners) / sample_size, advancers, decliners, sample_size


def _candidate_side(candidate: dict[str, Any]) -> str | None:
    option_type = candidate.get("option_type")
    if option_type == OptionType.CALL or getattr(option_type, "value", None) == "call":
        return "bullish"
    if option_type == OptionType.PUT or getattr(option_type, "value", None) == "put":
        return "bearish"
    if candidate.get("stage2"):
        return "bullish"
    if candidate.get("stage4"):
        return "bearish"
    return None


def _compute_candidate_balance(
    qualified_candidates: list[dict[str, Any]],
) -> tuple[float | None, int, int]:
    bullish = 0
    bearish = 0
    for candidate in qualified_candidates:
        side = _candidate_side(candidate)
        if side == "bullish":
            bullish += 1
        elif side == "bearish":
            bearish += 1
    total = bullish + bearish
    if total == 0:
        return None, bullish, bearish
    return (bullish - bearish) / total, bullish, bearish


def classify_intraday_session_regime(
    *,
    snapshot_rows: list[dict[str, Any]],
    qualified_candidates: list[dict[str, Any]],
) -> IntradaySessionRegimeSnapshot:
    cfg = settings.intraday_session_regime

    proxy_symbol, proxy_row = _extract_market_proxy(snapshot_rows)
    proxy_reference = None
    proxy_change_pct = None
    proxy_vs_vwap_pct = None
    if proxy_row is not None:
        last = proxy_row.get("last")
        day_open = proxy_row.get("day_open")
        prev_close = proxy_row.get("prev_close")
        reference = None
        if isinstance(day_open, int | float) and day_open > 0:
            reference = day_open
            proxy_reference = "day_open"
        elif isinstance(prev_close, int | float) and prev_close > 0:
            reference = prev_close
            proxy_reference = "prev_close"
        if isinstance(last, int | float):
            proxy_change_pct = _safe_pct_change(
                float(last), float(reference) if reference else None
            )
            vwap = proxy_row.get("vwap")
            if isinstance(vwap, int | float) and vwap > 0:
                proxy_vs_vwap_pct = _safe_pct_change(float(last), float(vwap))

    breadth_balance, advancers, decliners, breadth_sample_size = _compute_breadth_balance(
        snapshot_rows
    )
    candidate_balance, bullish_count, bearish_count = _compute_candidate_balance(
        qualified_candidates
    )

    score = 0
    signals: list[str] = []
    for value, threshold, name in (
        (proxy_change_pct, cfg.proxy_move_open_threshold_pct, "proxy_open"),
        (proxy_vs_vwap_pct, cfg.proxy_move_vwap_threshold_pct, "proxy_vwap"),
        (breadth_balance, cfg.breadth_balance_threshold, "breadth"),
        (candidate_balance, cfg.candidate_balance_threshold, "candidate_balance"),
    ):
        delta, signal = _signal_from_threshold(value, threshold, name=name)
        score += delta
        if signal:
            signals.append(signal)

    if score >= cfg.trend_score_threshold:
        label = "trend_up"
    elif score <= -cfg.trend_score_threshold:
        label = "trend_down"
    else:
        label = "chop"

    return IntradaySessionRegimeSnapshot(
        label=label,
        market_proxy=proxy_symbol,
        proxy_reference=proxy_reference,
        proxy_change_pct=proxy_change_pct,
        proxy_vs_vwap_pct=proxy_vs_vwap_pct,
        breadth_balance=breadth_balance,
        breadth_advancers=advancers,
        breadth_decliners=decliners,
        breadth_sample_size=breadth_sample_size,
        candidate_balance=candidate_balance,
        bullish_candidate_count=bullish_count,
        bearish_candidate_count=bearish_count,
        score=score,
        signals=tuple(signals),
    )


def resolve_intraday_session_regime_size_multiplier(
    *,
    regime_label: str | None,
    option_type: OptionType | None = None,
) -> float:
    """Return the phase-2 sizing multiplier for the detected session regime.

    Current scope is intentionally conservative:
    - chop: reduce size for all trades
    - trend_up / trend_down: neutral sizing

    option_type is accepted so future side-aware regime sizing can stay in the
    same helper without changing the call shape again.
    """
    del option_type
    if regime_label == "chop":
        return settings.sizing_cascade.regime_chop_mult
    return 1.0
