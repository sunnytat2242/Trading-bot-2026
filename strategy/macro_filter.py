"""
Macro context filter (Rule 5) — market-level checks before trading.

Enforces hard blocks and size reductions based on macro conditions.
This runs AFTER regime classification and BEFORE signal evaluation.

Hard blocks (size_multiplier = 0.0):
    - Regime is CRISIS
    - FOMC meeting day
    - FOMC date coverage missing for the current year (stale calendar guard)
    - Ticker reports earnings today
    - Circuit breaker triggered (SPY down > 7% intraday)

Size reductions:
    - Regime HIGH_VOL → 0.5

Usage:
    from strategy.macro_filter import macro_filter

    result = await macro_filter.check(regime, vix, "AAPL")
    if not result.allowed:
        logger.info(f"Blocked: {result.reason}")

FOMC calendar maintenance
-------------------------
_FOMC_DATES contains all configured FOMC statement release dates (second day of each
two-day meeting).  Source: Federal Reserve Board — announced well in advance.

When the current year is not represented in _FOMC_DATES, every call returns
allowed=False with reason="fomc_dates_stale: no FOMC dates configured for <year>".
This is deliberate: silence would be more dangerous than a hard block.
Update _FOMC_DATES each year by adding the new year's dates before trading begins.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from config.settings import settings
from core.models import OptionType, Regime, Signal
from data.finnhub_client import finnhub

logger = logging.getLogger(__name__)


# ---- FOMC statement release dates (second day of each two-day meeting) ----
# Source: Federal Reserve Board — announced well in advance.
#
# HOW TO MAINTAIN THIS LIST
# Add the next calendar year's dates before the year begins.  Each entry is the
# *second* (statement-release) day of the two-day meeting.
#
# STALENESS GUARD
# If today's year is not present in this set, macro_filter.check() hard-blocks
# all trades with reason "fomc_dates_stale: no FOMC dates configured for <year>".
# That is intentional — silent pass-through is more dangerous than a hard block.
# The guard fires on the first trade attempt of any uncovered year, making the
# missing-update immediately visible in logs and Telegram alerts.

_FOMC_DATES: set[date] = {
    # 2026
    date(2026, 1, 28),
    date(2026, 3, 18),
    date(2026, 4, 29),
    date(2026, 6, 17),
    date(2026, 7, 29),
    date(2026, 9, 16),
    date(2026, 10, 28),
    date(2026, 12, 16),
}

# Circuit breaker threshold — SPY intraday drop that triggers a hard block.
# NYSE Level 1 halt is 7%; we use the same threshold.
_CIRCUIT_BREAKER_PCT = -0.07


def _fomc_covered_years() -> frozenset[int]:
    """Return the set of calendar years that have at least one entry in _FOMC_DATES."""
    return frozenset(d.year for d in _FOMC_DATES)


def _fomc_year_is_covered(year: int) -> bool:
    """Return True when at least one FOMC date is configured for *year*."""
    return year in _fomc_covered_years()


@dataclass
class MacroFilterResult:
    """Result of macro-level pre-trade checks."""

    allowed: bool
    size_multiplier: float  # 1.0 = full, 0.5 = half, 0.0 = blocked
    reason: str
    reason_code: str = ""
    checks: dict[str, bool] = field(default_factory=dict)

    def __repr__(self) -> str:
        status = "ALLOWED" if self.allowed else "BLOCKED"
        return (
            f"MacroFilterResult({status}, size={self.size_multiplier:.2f}, "
            f"reason='{self.reason}')"
        )


class MacroFilter:
    """
    Market-level gate that runs before any trade is placed.

    Checks macro conditions and returns whether trading is allowed,
    along with a position size multiplier. A multiplier of 0.0 means
    the trade is fully blocked.

    Designed to be stateless — each call evaluates current conditions
    independently. Caches earnings lookups per ticker per day to avoid
    redundant Finnhub API calls.
    """

    def __init__(self):
        # Cache: (ticker, date_str) → bool (has earnings today)
        self._earnings_cache: dict[tuple[str, str], bool] = {}

    async def check(
        self,
        regime: Regime,
        vix: float,
        ticker: str,
        spy_intraday_return: float | None = None,
        *,
        signal: Signal | None = None,
        ai_recommendation: str | None = None,
        ai_conviction: int | None = None,
        features: dict[str, Any] | None = None,
    ) -> MacroFilterResult:
        """
        Run all macro-level checks before allowing a trade.

        Args:
            regime: Current market regime from RegimeClassifier.
            vix: Current VIX level.
            ticker: The ticker symbol being evaluated.
            spy_intraday_return: SPY return from today's open (e.g. -0.05 = -5%).
                If None, circuit breaker check is skipped.

        Returns:
            MacroFilterResult with allowed flag, size multiplier, and reason.
        """
        today = datetime.now(UTC).date()
        checks: dict[str, bool] = {}

        # ---- Hard block 1: CRISIS regime ----
        crisis_blocked = regime == Regime.CRISIS
        checks["regime_crisis"] = not crisis_blocked

        if crisis_blocked:
            if settings.regime.crisis_policy == "restricted":
                return self._evaluate_crisis_regime_restrictions(
                    ticker=ticker,
                    vix=vix,
                    signal=signal,
                    ai_recommendation=ai_recommendation,
                    ai_conviction=ai_conviction,
                    features=features,
                    checks=checks,
                )
            reason_code = "regime_blocked_crisis_default"
            reason = f"{reason_code}: Regime is CRISIS (VIX={vix:.1f})"
            logger.warning("Macro filter BLOCKED %s: %s", ticker, reason)
            return MacroFilterResult(
                allowed=False,
                size_multiplier=0.0,
                reason=reason,
                reason_code=reason_code,
                checks=checks,
            )

        # ---- Hard block 2a: FOMC calendar staleness guard ----
        # If no dates are configured for today's year the calendar is out of date.
        # We hard-block rather than silently treating every day as FOMC-free.
        if not _fomc_year_is_covered(today.year):
            covered = sorted(_fomc_covered_years())
            reason_stale = (
                f"fomc_dates_stale: no FOMC dates configured for {today.year} "
                f"(covered years: {covered}) — update _FOMC_DATES in macro_filter.py"
            )
            logger.error("Macro filter BLOCKED %s: %s", ticker, reason_stale)
            checks["fomc_clear"] = False
            return MacroFilterResult(
                allowed=False,
                size_multiplier=0.0,
                reason=reason_stale,
                reason_code="fomc_dates_stale",
                checks=checks,
            )

        # ---- Hard block 2b: FOMC meeting day ----
        is_fomc = self._is_fomc_day(today)
        checks["fomc_clear"] = not is_fomc

        if is_fomc:
            if settings.is_paper and getattr(settings, "paper_test_ignore_fomc", False):
                logger.warning(
                    f"Macro filter override active in paper mode: allowing {ticker} on FOMC day ({today})"
                )
            else:
                logger.warning(f"Macro filter BLOCKED {ticker}: FOMC meeting day ({today})")
                return MacroFilterResult(
                    allowed=False,
                    size_multiplier=0.0,
                    reason=f"FOMC meeting day ({today})",
                    reason_code="fomc_meeting_day",
                    checks=checks,
                )

        # ---- Hard block 3: Earnings day or upcoming blackout window ----
        earnings_date = await self._find_upcoming_earnings(ticker, today)
        checks["earnings_clear"] = earnings_date is None

        if earnings_date is not None:
            days_away = (earnings_date - today).days
            if days_away == 0:
                reason_str = f"{ticker} reports earnings today ({today})"
            else:
                reason_str = (
                    f"{ticker} reports earnings in {days_away} day(s) ({earnings_date}) "
                    f"— entry blocked {settings.earnings.entry_blackout_days_before} days before"
                )
            logger.warning(f"Macro filter BLOCKED {ticker}: {reason_str}")
            return MacroFilterResult(
                allowed=False,
                size_multiplier=0.0,
                reason=reason_str,
                reason_code="earnings_blackout",
                checks=checks,
            )

        # ---- Hard block 4: Circuit breaker (SPY down > 7% intraday) ----
        circuit_breaker = False
        if spy_intraday_return is not None:
            circuit_breaker = spy_intraday_return <= _CIRCUIT_BREAKER_PCT
        checks["circuit_breaker_clear"] = not circuit_breaker

        if circuit_breaker:
            logger.critical(
                f"Macro filter BLOCKED {ticker}: circuit breaker triggered "
                f"(SPY intraday {spy_intraday_return:+.2%})"
            )
            return MacroFilterResult(
                allowed=False,
                size_multiplier=0.0,
                reason=(f"Circuit breaker: SPY down {spy_intraday_return:.2%} intraday"),
                reason_code="circuit_breaker",
                checks=checks,
            )

        # ---- Size reduction: HIGH_VOL regime ----
        size_multiplier = 1.0
        reason = "All macro checks passed"

        if regime == Regime.HIGH_VOL:
            size_multiplier = 0.5
            reason = f"HIGH_VOL regime — size reduced to 50% (VIX={vix:.1f})"
            logger.info(f"Macro filter: {ticker} — {reason}")

        checks["all_passed"] = True

        return MacroFilterResult(
            allowed=True,
            size_multiplier=size_multiplier,
            reason=reason,
            reason_code="high_vol_reduced" if regime == Regime.HIGH_VOL else "macro_checks_passed",
            checks=checks,
        )

    def _crisis_result(
        self,
        *,
        ticker: str,
        vix: float,
        allowed: bool,
        reason_code: str,
        detail: str,
        size_multiplier: float,
        checks: dict[str, bool],
    ) -> MacroFilterResult:
        reason = f"{reason_code}: {detail} (VIX={vix:.1f})"
        log_fn = logger.info if allowed else logger.warning
        status = "ALLOWED" if allowed else "BLOCKED"
        log_fn("Macro filter %s %s in CRISIS restricted mode: %s", status, ticker, reason)
        return MacroFilterResult(
            allowed=allowed,
            size_multiplier=size_multiplier,
            reason=reason,
            reason_code=reason_code,
            checks=checks,
        )

    def _evaluate_crisis_regime_restrictions(
        self,
        *,
        ticker: str,
        vix: float,
        signal: Signal | None,
        ai_recommendation: str | None,
        ai_conviction: int | None,
        features: dict[str, Any] | None,
        checks: dict[str, bool],
    ) -> MacroFilterResult:
        cfg = settings.regime
        checks["crisis_restricted_mode"] = True

        if signal is None or not isinstance(signal.fingerprint, dict):
            checks["crisis_metadata_complete"] = False
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_missing_metadata",
                detail="missing signal fingerprint metadata",
                size_multiplier=0.0,
                checks=checks,
            )

        fingerprint = signal.fingerprint or {}
        required_fields: list[str] = ["setup_type", "bars_since_event", "entry_intraday_chg"]
        if cfg.crisis_require_large_cap_or_liquid:
            required_fields.append("avg_dollar_volume_20")
        missing_fields = [field for field in required_fields if field not in fingerprint]
        if cfg.crisis_fail_closed_on_missing_metadata and missing_fields:
            checks["crisis_metadata_complete"] = False
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_missing_metadata",
                detail=f"missing fields: {', '.join(sorted(missing_fields))}",
                size_multiplier=0.0,
                checks=checks,
            )
        checks["crisis_metadata_complete"] = True

        setup_type = str(fingerprint.get("setup_type") or "").lower()
        checks["crisis_setup_type_allowed"] = setup_type in {
            str(item).lower() for item in cfg.crisis_allowed_setup_types
        }
        if not checks["crisis_setup_type_allowed"]:
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_blocked_setup_type",
                detail=f"setup_type={setup_type or 'missing'} not allowed",
                size_multiplier=0.0,
                checks=checks,
            )

        is_reversal_trade = bool(fingerprint.get("is_reversal_trade", False))
        checks["crisis_not_reversal"] = not is_reversal_trade
        if is_reversal_trade:
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_blocked_reversal",
                detail="reversal trades remain blocked in CRISIS restricted mode",
                size_multiplier=0.0,
                checks=checks,
            )

        ticker_allowlist = {str(item).upper() for item in cfg.crisis_large_cap_tickers}
        ticker_allowlisted = ticker.upper() in ticker_allowlist
        is_large_cap_class = bool(
            fingerprint.get("is_mega_cap", False) or fingerprint.get("is_index_etf", False)
        )
        avg_dollar_volume_20 = float(fingerprint.get("avg_dollar_volume_20", 0.0) or 0.0)
        liquid_enough = avg_dollar_volume_20 >= float(cfg.crisis_min_underlying_adv20)
        checks["crisis_large_cap_or_liquid"] = (
            ticker_allowlisted or is_large_cap_class or liquid_enough
        )
        if cfg.crisis_require_large_cap_or_liquid and not checks["crisis_large_cap_or_liquid"]:
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_blocked_ineligible_class",
                detail="ticker is not allowlisted and lacks large-cap/liquid qualification",
                size_multiplier=0.0,
                checks=checks,
            )

        recommendation = str(ai_recommendation or "").lower()
        if cfg.crisis_fail_closed_on_missing_metadata and not recommendation:
            checks["crisis_ai_allowed"] = False
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_missing_metadata",
                detail="missing AI recommendation for CRISIS restricted mode",
                size_multiplier=0.0,
                checks=checks,
            )
        checks["crisis_ai_allowed"] = recommendation in {
            str(item).lower() for item in cfg.crisis_allowed_ai_recommendations
        }
        if recommendation in {"avoid", "weak"}:
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_blocked_ai_avoid",
                detail=f"AI recommendation={recommendation}",
                size_multiplier=0.0,
                checks=checks,
            )
        if not checks["crisis_ai_allowed"]:
            conviction_detail = ""
            if ai_conviction is not None:
                conviction_detail = f", conviction={int(ai_conviction)}"
            return self._crisis_result(
                ticker=ticker,
                vix=vix,
                allowed=False,
                reason_code="regime_restricted_blocked_ai_not_allowed",
                detail=f"AI recommendation={recommendation or 'missing'}{conviction_detail}",
                size_multiplier=0.0,
                checks=checks,
            )

        if cfg.crisis_block_overbought_breakout_longs and signal.option_type == OptionType.CALL:
            if features is None and cfg.crisis_fail_closed_on_missing_metadata:
                checks["crisis_overbought_breakout_clear"] = False
                return self._crisis_result(
                    ticker=ticker,
                    vix=vix,
                    allowed=False,
                    reason_code="regime_restricted_missing_metadata",
                    detail="missing features for overbought breakout check",
                    size_multiplier=0.0,
                    checks=checks,
                )
            bars_since_event = int(fingerprint.get("bars_since_event", -1) or -1)
            entry_intraday_chg = float(fingerprint.get("entry_intraday_chg", 0.0) or 0.0)
            rsi_14 = None if features is None else features.get("rsi_14", features.get("rsi"))
            stochastic_k = None if features is None else features.get("stochastic_k")
            if cfg.crisis_fail_closed_on_missing_metadata and (
                rsi_14 is None or stochastic_k is None
            ):
                checks["crisis_overbought_breakout_clear"] = False
                return self._crisis_result(
                    ticker=ticker,
                    vix=vix,
                    allowed=False,
                    reason_code="regime_restricted_missing_metadata",
                    detail="missing RSI/Stochastic metadata for overbought breakout check",
                    size_multiplier=0.0,
                    checks=checks,
                )
            overbought = (rsi_14 is not None and float(rsi_14) >= 70.0) or (
                stochastic_k is not None and float(stochastic_k) >= 80.0
            )
            breakout_like = setup_type == "impulse" or bars_since_event == 0
            checks["crisis_overbought_breakout_clear"] = not (
                overbought and breakout_like and entry_intraday_chg > 0
            )
            if not checks["crisis_overbought_breakout_clear"]:
                return self._crisis_result(
                    ticker=ticker,
                    vix=vix,
                    allowed=False,
                    reason_code="regime_restricted_blocked_overbought_breakout",
                    detail=(
                        f"CALL overbought breakout risk (RSI={float(rsi_14 or 0.0):.1f}, "
                        f"StochK={float(stochastic_k or 0.0):.1f}, "
                        f"bars_since_event={bars_since_event})"
                    ),
                    size_multiplier=0.0,
                    checks=checks,
                )

        checks["all_passed"] = True
        return self._crisis_result(
            ticker=ticker,
            vix=vix,
            allowed=True,
            reason_code="regime_restricted_allowed_reduced_size",
            detail=(
                "restricted CRISIS participation allowed with reduced size"
                f" and time_stop_days={int(cfg.crisis_reduced_time_stop_days)}"
            ),
            size_multiplier=float(cfg.crisis_position_size_multiplier),
            checks=checks,
        )

    # ================================================================
    # Internal checks
    # ================================================================

    def _is_fomc_day(self, today: date) -> bool:
        """Return True when *today* is a configured FOMC statement release day."""
        return today in _FOMC_DATES

    async def _find_upcoming_earnings(self, ticker: str, today: date) -> date | None:
        """
        Return the next earnings date within the blackout window, or None.

        Checks today through today + entry_blackout_days_before calendar days.
        Uses a per-day cache to avoid redundant Finnhub calls within a scan cycle.
        """
        today_str = today.isoformat()
        cache_key = (ticker, today_str)

        if cache_key in self._earnings_cache:
            cached = self._earnings_cache[cache_key]
            # Cached value is a date string or None
            return date.fromisoformat(cached) if cached else None

        blackout_days = settings.earnings.entry_blackout_days_before
        cutoff = today + timedelta(days=blackout_days)

        try:
            earnings = await finnhub.get_earnings_calendar(ticker)
            earnings_date: date | None = None
            for entry in earnings:
                entry_date_str = entry.get("date")
                if not entry_date_str:
                    continue
                try:
                    entry_date = date.fromisoformat(entry_date_str)
                except ValueError:
                    continue
                if today <= entry_date <= cutoff:
                    # Pick the soonest earnings date in the window
                    if earnings_date is None or entry_date < earnings_date:
                        earnings_date = entry_date

            self._earnings_cache[cache_key] = earnings_date.isoformat() if earnings_date else None
            return earnings_date

        except Exception as e:
            logger.error(
                f"Failed to check earnings calendar for {ticker}: {e}. "
                "Assuming no earnings (fail-open to avoid blocking trades "
                "due to API errors)."
            )
            self._earnings_cache[cache_key] = None
            return None

    def clear_cache(self) -> None:
        """Clear the earnings cache. Call at start of each trading day."""
        self._earnings_cache.clear()
        logger.debug("Macro filter earnings cache cleared")

    def get_status(self) -> dict:
        """Return current filter status for dashboard/monitoring."""
        today = datetime.now(UTC).date()
        covered = sorted(_fomc_covered_years())
        return {
            "fomc_today": self._is_fomc_day(today),
            "fomc_year_covered": _fomc_year_is_covered(today.year),
            "fomc_covered_years": covered,
            "earnings_cache_size": len(self._earnings_cache),
            "circuit_breaker_threshold": f"{_CIRCUIT_BREAKER_PCT:.0%}",
            "fomc_dates_loaded": len(_FOMC_DATES),
        }


# ---- Singleton ----
macro_filter = MacroFilter()
