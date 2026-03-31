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

from config.settings import settings
from core.models import Regime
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
            logger.warning(f"Macro filter BLOCKED {ticker}: regime is CRISIS (VIX={vix:.1f})")
            return MacroFilterResult(
                allowed=False,
                size_multiplier=0.0,
                reason=f"Regime is CRISIS (VIX={vix:.1f})",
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
