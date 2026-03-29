from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from config.settings import settings
from engines.options.models import DirectionDecision, MarketBias
from services.unusual_whales_client import unusual_whales
from strategy.whale_filter import WhaleFilterResult, evaluate_whale_filter


@dataclass(slots=True)
class WhaleReversalResult:
    verdict: str
    reason: str
    confidence: float = 0.0
    context: dict[str, object] = field(default_factory=dict)


def _coerce_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sign_to_direction(value: float) -> str:
    if value > 0:
        return "bullish"
    if value < 0:
        return "bearish"
    return "mixed"


class WhaleEngine:
    """Thin runtime wrapper for all optional whale-flow behavior.

    This keeps the main scan cycle from knowing where whale data comes from or
    how the post-macro filter should be evaluated. A single master switch lives
    at ``settings.whale_engine.enabled``.
    """

    def is_enabled(self) -> bool:
        return bool(settings.whale_engine.enabled)

    def should_run_filter(self) -> bool:
        return self.is_enabled() and bool(settings.whale_filter.enabled)

    def should_fetch_enrichment(self) -> bool:
        return self.should_run_filter() and bool(settings.unusual_whales.enabled)

    def should_run_reversal_confirmation(self) -> bool:
        return (
            self.is_enabled()
            and bool(settings.whale_engine.reversal_enabled)
            and bool(settings.unusual_whales.enabled)
        )

    def reversal_telemetry_enabled(self) -> bool:
        return self.is_enabled() and bool(settings.whale_engine.reversal_telemetry_enabled)

    def reversal_confidence_enabled(self) -> bool:
        return self.is_enabled() and bool(settings.whale_engine.reversal_confidence_enabled)

    def reversal_strictness_mode(self) -> str:
        normalized = str(settings.whale_engine.reversal_strictness_mode or "").strip().lower()
        if normalized in {"balanced", "strict"}:
            return normalized
        return "loose"

    async def fetch_enrichment(self, ticker: str) -> dict[str, Any] | None:
        if not self.should_fetch_enrichment():
            return None
        return await unusual_whales.get_whale_data(ticker)

    async def fetch_reversal_context(self) -> dict[str, list[dict[str, Any]]] | None:
        if not self.should_run_reversal_confirmation():
            return None

        market_tide_task = unusual_whales.get_market_tide(interval_5m=True)
        spy_tide_task = unusual_whales.get_etf_tide("SPY")
        qqq_tide_task = unusual_whales.get_etf_tide("QQQ")
        greek_timeframe = str(settings.whale_engine.reversal_greek_timeframe or "").strip() or None
        strike_limit = int(settings.whale_engine.reversal_spot_strike_limit)
        spx_greek_task = unusual_whales.get_greek_exposure("SPX", timeframe=greek_timeframe)
        spy_greek_task = unusual_whales.get_greek_exposure("SPY", timeframe=greek_timeframe)
        spx_strike_task = unusual_whales.get_spot_exposures_by_strike("SPX", limit=strike_limit)
        spy_strike_task = unusual_whales.get_spot_exposures_by_strike("SPY", limit=strike_limit)

        (
            market_tide,
            spy_tide,
            qqq_tide,
            spx_greek,
            spy_greek,
            spx_strike,
            spy_strike,
        ) = await asyncio.gather(
            market_tide_task,
            spy_tide_task,
            qqq_tide_task,
            spx_greek_task,
            spy_greek_task,
            spx_strike_task,
            spy_strike_task,
            return_exceptions=True,
        )

        context = {
            "market_tide": market_tide if isinstance(market_tide, list) else [],
            "spy_tide": spy_tide if isinstance(spy_tide, list) else [],
            "qqq_tide": qqq_tide if isinstance(qqq_tide, list) else [],
            "spx_greek": spx_greek if isinstance(spx_greek, list) else [],
            "spy_greek": spy_greek if isinstance(spy_greek, list) else [],
            "spx_strike": spx_strike if isinstance(spx_strike, list) else [],
            "spy_strike": spy_strike if isinstance(spy_strike, list) else [],
        }
        if not any(context.values()):
            return None
        return context

    def extract_whale_data(self, enrichment: object) -> dict[str, object] | None:
        if not isinstance(enrichment, dict):
            return None
        nested = enrichment.get("whale_data")
        if isinstance(nested, dict):
            return nested

        whale_fields = (
            "ncp_net",
            "npp_zscore",
            "uwd_direction",
            "flow_structure",
            "volume",
            "open_interest",
            "side",
            "is_multileg",
        )
        if any(field in enrichment for field in whale_fields):
            return {field: enrichment.get(field) for field in whale_fields}
        return None

    def evaluate_signal(
        self,
        signal: Any,
        enrichment: object,
    ) -> WhaleFilterResult:
        if bool(getattr(signal, "fingerprint", {}).get("is_reversal_trade")):
            return WhaleFilterResult(allow=True, reason="reversal_bypass", score_adjust=0)

        whale_data = self.extract_whale_data(enrichment)
        return evaluate_whale_filter(
            signal,
            whale_data,
            strong_ncp_net_threshold=settings.whale_filter.strong_ncp_net_threshold,
            prefer_native_opening_signals=settings.whale_filter.prefer_native_opening_signals,
        )

    def _classify_tide_direction(self, rows: list[dict[str, Any]]) -> str:
        sample_count = int(settings.whale_engine.reversal_required_tide_samples)
        if len(rows) < sample_count:
            return "mixed"

        min_share = float(settings.whale_engine.reversal_tide_min_directional_share)
        directions: list[str] = []
        for row in rows[-sample_count:]:
            net_call = _coerce_float(row.get("net_call_premium")) or 0.0
            net_put = _coerce_float(row.get("net_put_premium")) or 0.0
            total = abs(net_call) + abs(net_put)
            net_premium = net_call + net_put
            if total <= 1e-9:
                directions.append("mixed")
                continue
            directional_share = abs(net_premium) / total
            if directional_share < min_share or abs(net_premium) <= 1e-9:
                directions.append("mixed")
                continue
            directions.append(_sign_to_direction(net_premium))

        if not directions:
            return "mixed"
        first = directions[0]
        if first == "mixed":
            return "mixed"
        if all(direction == first for direction in directions):
            return first
        return "mixed"

    def _classify_greek_exposure_direction(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        if not rows:
            return {"gamma": "mixed", "charm": "mixed"}

        latest = rows[-1]
        gamma_value = (_coerce_float(latest.get("call_gamma")) or 0.0) + (
            _coerce_float(latest.get("put_gamma")) or 0.0
        )
        charm_value = (_coerce_float(latest.get("call_charm")) or 0.0) + (
            _coerce_float(latest.get("put_charm")) or 0.0
        )

        gamma_history = [
            abs(
                (_coerce_float(row.get("call_gamma")) or 0.0)
                + (_coerce_float(row.get("put_gamma")) or 0.0)
            )
            for row in rows[-5:]
        ]
        charm_history = [
            abs(
                (_coerce_float(row.get("call_charm")) or 0.0)
                + (_coerce_float(row.get("put_charm")) or 0.0)
            )
            for row in rows[-5:]
        ]
        significance_ratio = float(settings.whale_engine.reversal_exposure_significance_ratio)
        gamma_threshold = (
            (median([value for value in gamma_history if value > 1e-9]) * significance_ratio)
            if any(value > 1e-9 for value in gamma_history)
            else 0.0
        )
        charm_threshold = (
            (median([value for value in charm_history if value > 1e-9]) * significance_ratio)
            if any(value > 1e-9 for value in charm_history)
            else 0.0
        )

        gamma_direction = "mixed"
        if abs(gamma_value) >= gamma_threshold and abs(gamma_value) > 1e-9:
            gamma_direction = _sign_to_direction(gamma_value)

        charm_direction = "mixed"
        if abs(charm_value) >= charm_threshold and abs(charm_value) > 1e-9:
            charm_direction = _sign_to_direction(charm_value)

        return {
            "gamma": gamma_direction,
            "charm": charm_direction,
        }

    def _reversal_confidence(
        self,
        *,
        supportive_category_hits: int,
        contradictory_category_hits: int,
    ) -> float:
        if not self.reversal_confidence_enabled():
            return 0.0
        dominant_hits = max(supportive_category_hits, contradictory_category_hits)
        return round(min(dominant_hits / 3.0, 1.0), 4)

    def _classify_spot_wall_direction(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        if not rows:
            return {"gamma": "mixed", "charm": "mixed"}

        nearest_rows = rows
        latest_price = _coerce_float(rows[-1].get("price"))
        if latest_price is not None and latest_price > 0:
            distance_pct = float(settings.whale_engine.reversal_spot_wall_distance_pct)
            filtered_rows: list[dict[str, Any]] = []
            for row in rows:
                strike_value = _coerce_float(
                    row.get("strike") or row.get("strike_price") or row.get("exercise_price")
                )
                if strike_value is None or strike_value <= 0:
                    continue
                if abs(strike_value - latest_price) / latest_price <= distance_pct:
                    filtered_rows.append(row)
            if filtered_rows:
                nearest_rows = filtered_rows

        gamma_value = sum(
            (_coerce_float(row.get("call_gamma_oi")) or 0.0)
            + (_coerce_float(row.get("put_gamma_oi")) or 0.0)
            for row in nearest_rows
        )
        charm_value = sum(
            (_coerce_float(row.get("call_charm_oi")) or 0.0)
            + (_coerce_float(row.get("put_charm_oi")) or 0.0)
            for row in nearest_rows
        )

        gamma_direction = _sign_to_direction(gamma_value) if abs(gamma_value) > 1e-9 else "mixed"
        charm_direction = _sign_to_direction(charm_value) if abs(charm_value) > 1e-9 else "mixed"

        return {
            "gamma": gamma_direction,
            "charm": charm_direction,
        }

    def evaluate_reversal(
        self,
        decision: DirectionDecision | None,
        context: dict[str, list[dict[str, Any]]] | None,
    ) -> WhaleReversalResult:
        if decision is None or not decision.is_reversal:
            return WhaleReversalResult(verdict="neutral", reason="not_reversal")
        if not context:
            return WhaleReversalResult(verdict="neutral", reason="no_reversal_whale_data")

        desired_direction = "bullish" if decision.bias == MarketBias.BULLISH else "bearish"
        opposite_direction = "bearish" if desired_direction == "bullish" else "bullish"

        summary = {
            "market_tide": self._classify_tide_direction(context.get("market_tide", [])),
            "spy_tide": self._classify_tide_direction(context.get("spy_tide", [])),
            "qqq_tide": self._classify_tide_direction(context.get("qqq_tide", [])),
            "spx_greek": self._classify_greek_exposure_direction(context.get("spx_greek", [])),
            "spy_greek": self._classify_greek_exposure_direction(context.get("spy_greek", [])),
            "spx_wall": self._classify_spot_wall_direction(context.get("spx_strike", [])),
            "spy_wall": self._classify_spot_wall_direction(context.get("spy_strike", [])),
        }

        tide_votes = (summary["market_tide"], summary["spy_tide"], summary["qqq_tide"])
        supportive_tides = sum(1 for vote in tide_votes if vote == desired_direction)
        contradictory_tides = sum(1 for vote in tide_votes if vote == opposite_direction)
        supportive_gamma = sum(
            1
            for vote in (
                summary["spx_greek"]["gamma"],
                summary["spy_greek"]["gamma"],
                summary["spx_wall"]["gamma"],
                summary["spy_wall"]["gamma"],
            )
            if vote == desired_direction
        )
        contradictory_gamma = sum(
            1
            for vote in (
                summary["spx_greek"]["gamma"],
                summary["spy_greek"]["gamma"],
                summary["spx_wall"]["gamma"],
                summary["spy_wall"]["gamma"],
            )
            if vote == opposite_direction
        )
        supportive_charm = sum(
            1
            for vote in (
                summary["spx_greek"]["charm"],
                summary["spy_greek"]["charm"],
                summary["spx_wall"]["charm"],
                summary["spy_wall"]["charm"],
            )
            if vote == desired_direction
        )
        contradictory_charm = sum(
            1
            for vote in (
                summary["spx_greek"]["charm"],
                summary["spy_greek"]["charm"],
                summary["spx_wall"]["charm"],
                summary["spy_wall"]["charm"],
            )
            if vote == opposite_direction
        )

        min_alignment_votes = int(settings.whale_engine.reversal_min_tide_alignment_votes)
        supportive_category_hits = sum(
            (
                int(supportive_tides >= min_alignment_votes),
                int(supportive_gamma >= 1),
                int(supportive_charm >= 1),
            )
        )
        contradictory_category_hits = sum(
            (
                int(contradictory_tides >= min_alignment_votes),
                int(contradictory_gamma >= 1),
                int(contradictory_charm >= 1),
            )
        )
        supportive_total_votes = supportive_tides + supportive_gamma + supportive_charm
        contradictory_total_votes = contradictory_tides + contradictory_gamma + contradictory_charm
        strictness_mode = self.reversal_strictness_mode()
        confidence = self._reversal_confidence(
            supportive_category_hits=supportive_category_hits,
            contradictory_category_hits=contradictory_category_hits,
        )

        details = {
            **summary,
            "strictness_mode": strictness_mode,
            "supportive_tides": supportive_tides,
            "contradictory_tides": contradictory_tides,
            "supportive_gamma": supportive_gamma,
            "contradictory_gamma": contradictory_gamma,
            "supportive_charm": supportive_charm,
            "contradictory_charm": contradictory_charm,
            "supportive_category_hits": supportive_category_hits,
            "contradictory_category_hits": contradictory_category_hits,
            "supportive_total_votes": supportive_total_votes,
            "contradictory_total_votes": contradictory_total_votes,
        }
        if strictness_mode == "strict":
            should_veto = contradictory_category_hits >= 3
            should_confirm = (
                supportive_category_hits >= 3
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma == 0
                and contradictory_charm == 0
            )
        elif strictness_mode == "balanced":
            should_veto = contradictory_category_hits >= 3
            should_confirm = (
                supportive_category_hits >= 2
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma == 0
            )
        else:
            should_veto = (
                contradictory_tides >= min_alignment_votes and contradictory_category_hits >= 2
            )
            should_confirm = (
                supportive_category_hits >= 2
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma == 0
            )

        if should_veto:
            return WhaleReversalResult(
                verdict="veto",
                reason="uw_reversal_contradiction",
                confidence=confidence,
                context=details,
            )

        if should_confirm:
            return WhaleReversalResult(
                verdict="confirm",
                reason="uw_reversal_confirmation",
                confidence=confidence,
                context=details,
            )

        return WhaleReversalResult(
            verdict="neutral",
            reason="uw_reversal_neutral",
            confidence=confidence,
            context=details,
        )

    async def assess_reversal(self, decision: DirectionDecision | None) -> WhaleReversalResult:
        if not self.should_run_reversal_confirmation():
            return WhaleReversalResult(verdict="neutral", reason="whale_reversal_disabled")
        context = await self.fetch_reversal_context()
        return self.evaluate_reversal(decision, context)

    def neutralize_reversal_decision(
        self,
        decision: DirectionDecision | None,
        *,
        reason: str,
    ) -> DirectionDecision | None:
        if decision is None:
            return None

        reasons = list(decision.reasons)
        if reason:
            reasons.append(reason)

        return DirectionDecision(
            bias=MarketBias.NEUTRAL,
            confidence=0.5,
            reasons=reasons,
            intraday_conflict=decision.intraday_conflict,
            structural_bias=decision.structural_bias,
            reversal_info=None,
            vix_level=decision.vix_level,
        )

    async def close(self) -> None:
        await unusual_whales.close()


whale_engine = WhaleEngine()
