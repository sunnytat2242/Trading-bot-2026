"""Tests for strategy/macro_filter.py — macro-level pre-trade gate."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from core.models import Regime
from strategy.macro_filter import (
    _FOMC_DATES,
    MacroFilter,
    _fomc_covered_years,
    _fomc_year_is_covered,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_filter() -> MacroFilter:
    return MacroFilter()


def _patch_today(d: date):
    """Patch datetime.now(UTC).date() inside macro_filter to return d."""
    dt = datetime(d.year, d.month, d.day, 10, 0, 0, tzinfo=UTC)
    return patch("strategy.macro_filter.datetime", wraps=datetime, **{"now.return_value": dt})


def _patch_earnings(earnings_date: date | None):
    """Patch _find_upcoming_earnings to return a fixed date (or None)."""
    return patch.object(
        MacroFilter,
        "_find_upcoming_earnings",
        new=AsyncMock(return_value=earnings_date),
    )


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


class TestFomcHelpers:
    def test_covered_years_contains_2026(self):
        assert 2026 in _fomc_covered_years()

    def test_year_is_covered_true_for_2026(self):
        assert _fomc_year_is_covered(2026) is True

    def test_year_is_covered_false_for_2027(self):
        # 2027 is not yet in _FOMC_DATES — stale guard must fire
        assert _fomc_year_is_covered(2027) is False

    def test_fomc_dates_has_eight_entries_for_2026(self):
        dates_2026 = [d for d in _FOMC_DATES if d.year == 2026]
        assert len(dates_2026) == 8


# ---------------------------------------------------------------------------
# FOMC staleness guard (Hard block 2a)
# ---------------------------------------------------------------------------


class TestFomcStalenessGuard:
    @pytest.mark.asyncio
    async def test_uncovered_year_hard_blocks(self):
        """When today's year has no FOMC dates, every trade must be blocked."""
        f = _make_filter()
        future_date = date(2027, 6, 15)  # year not in _FOMC_DATES

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is False
        assert result.size_multiplier == 0.0

    @pytest.mark.asyncio
    async def test_uncovered_year_reason_contains_staleness_key(self):
        f = _make_filter()
        future_date = date(2027, 6, 15)

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert "fomc_dates_stale" in result.reason

    @pytest.mark.asyncio
    async def test_uncovered_year_reason_names_the_year(self):
        f = _make_filter()
        future_date = date(2027, 6, 15)

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert "2027" in result.reason

    @pytest.mark.asyncio
    async def test_uncovered_year_reason_lists_covered_years(self):
        f = _make_filter()
        future_date = date(2027, 6, 15)

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        # Must tell the operator which years ARE covered so they know what to add
        assert "2026" in result.reason

    @pytest.mark.asyncio
    async def test_uncovered_year_reason_contains_update_instruction(self):
        f = _make_filter()
        future_date = date(2027, 6, 15)

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        # Must direct operator to the right file to fix the problem
        assert "macro_filter.py" in result.reason

    @pytest.mark.asyncio
    async def test_uncovered_year_sets_fomc_clear_false(self):
        f = _make_filter()
        future_date = date(2027, 6, 15)

        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.checks.get("fomc_clear") is False

    @pytest.mark.asyncio
    async def test_staleness_fires_even_on_safe_regime(self):
        """The staleness guard must fire regardless of regime — not just CRISIS."""
        f = _make_filter()
        future_date = date(2027, 3, 1)

        for regime in (Regime.TRENDING, Regime.HIGH_VOL, Regime.MEAN_REVERSION):
            with _patch_today(future_date):
                result = await f.check(
                    regime=regime,
                    vix=12.0,
                    ticker="SPY",
                    spy_intraday_return=0.0,
                )
            assert result.allowed is False, f"Expected block for regime={regime}"
            assert "fomc_dates_stale" in result.reason

    @pytest.mark.asyncio
    async def test_staleness_fires_before_earnings_check(self):
        """Staleness guard is hard block 2a — fires before earnings check (2b+)."""
        f = _make_filter()
        future_date = date(2027, 6, 15)

        # Even if earnings check would also block, we should see the staleness reason
        with _patch_today(future_date):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert "fomc_dates_stale" in result.reason
        # earnings_clear should not be set (check never reached)
        assert "earnings_clear" not in result.checks


# ---------------------------------------------------------------------------
# FOMC day block (Hard block 2b) — covered year, known date
# ---------------------------------------------------------------------------


class TestFomcDayBlock:
    @pytest.mark.asyncio
    async def test_known_fomc_date_blocks(self):
        """A date that is in _FOMC_DATES must block trading."""
        f = _make_filter()
        fomc_day = date(2026, 1, 28)  # first 2026 FOMC date

        with _patch_today(fomc_day), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is False
        assert result.size_multiplier == 0.0
        assert str(fomc_day) in result.reason

    @pytest.mark.asyncio
    async def test_non_fomc_date_in_covered_year_passes_fomc_check(self):
        """A normal trading day in 2026 must not be FOMC-blocked."""
        f = _make_filter()
        normal_day = date(2026, 2, 10)  # between FOMC dates

        with _patch_today(normal_day), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is True
        assert "fomc" not in result.reason.lower()

    @pytest.mark.asyncio
    async def test_fomc_check_passes_for_each_non_fomc_2026_date(self):
        """Spot-check: two known non-FOMC days in covered year pass."""
        f = _make_filter()
        non_fomc_days = [date(2026, 5, 1), date(2026, 8, 15)]

        for d in non_fomc_days:
            with _patch_today(d), _patch_earnings(None):
                result = await f.check(
                    regime=Regime.TRENDING,
                    vix=15.0,
                    ticker="AAPL",
                    spy_intraday_return=0.0,
                )
            assert result.allowed is True, f"Expected PASS on {d}"

    @pytest.mark.asyncio
    async def test_fomc_clear_check_key_true_on_non_fomc_day(self):
        f = _make_filter()
        normal_day = date(2026, 2, 10)

        with _patch_today(normal_day), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
            )

        assert result.checks["fomc_clear"] is True


# ---------------------------------------------------------------------------
# CRISIS regime block (Hard block 1)
# ---------------------------------------------------------------------------


class TestCrisisBlock:
    @pytest.mark.asyncio
    async def test_crisis_regime_blocks(self):
        f = _make_filter()
        normal_day = date(2026, 2, 10)

        with _patch_today(normal_day):
            result = await f.check(
                regime=Regime.CRISIS,
                vix=45.0,
                ticker="AAPL",
            )

        assert result.allowed is False
        assert result.size_multiplier == 0.0
        assert "CRISIS" in result.reason

    @pytest.mark.asyncio
    async def test_crisis_block_fires_before_fomc_check(self):
        """CRISIS is hard block 1; staleness guard is 2a — CRISIS fires first."""
        f = _make_filter()
        fomc_day = date(2026, 1, 28)

        with _patch_today(fomc_day):
            result = await f.check(
                regime=Regime.CRISIS,
                vix=50.0,
                ticker="AAPL",
            )

        # CRISIS reason, not FOMC reason
        assert "CRISIS" in result.reason
        assert "fomc" not in result.reason.lower()


# ---------------------------------------------------------------------------
# Earnings blackout block (Hard block 3)
# ---------------------------------------------------------------------------


class TestEarningsBlock:
    @pytest.mark.asyncio
    async def test_earnings_today_blocks(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(today):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
            )

        assert result.allowed is False
        assert "today" in result.reason

    @pytest.mark.asyncio
    async def test_earnings_in_blackout_blocks(self):
        f = _make_filter()
        today = date(2026, 2, 10)
        earnings_soon = date(2026, 2, 12)  # 2 days away

        with _patch_today(today), _patch_earnings(earnings_soon):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
            )

        assert result.allowed is False
        assert "2" in result.reason  # "2 day(s)"

    @pytest.mark.asyncio
    async def test_no_earnings_passes(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
            )

        assert result.allowed is True
        assert result.checks["earnings_clear"] is True


# ---------------------------------------------------------------------------
# Circuit breaker block (Hard block 4)
# ---------------------------------------------------------------------------


class TestCircuitBreaker:
    @pytest.mark.asyncio
    async def test_spy_down_7pct_blocks(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=20.0,
                ticker="SPY",
                spy_intraday_return=-0.07,
            )

        assert result.allowed is False
        assert "Circuit breaker" in result.reason

    @pytest.mark.asyncio
    async def test_spy_down_more_than_7pct_blocks(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=30.0,
                ticker="SPY",
                spy_intraday_return=-0.10,
            )

        assert result.allowed is False

    @pytest.mark.asyncio
    async def test_spy_down_less_than_7pct_passes(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=20.0,
                ticker="SPY",
                spy_intraday_return=-0.05,
            )

        assert result.allowed is True

    @pytest.mark.asyncio
    async def test_spy_intraday_none_skips_circuit_breaker(self):
        """If spy_intraday_return is None the circuit breaker check must be skipped."""
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=20.0,
                ticker="SPY",
                spy_intraday_return=None,
            )

        assert result.allowed is True
        # check key is not set when skipped
        assert result.checks.get("circuit_breaker_clear") is True


# ---------------------------------------------------------------------------
# HIGH_VOL size reduction
# ---------------------------------------------------------------------------


class TestHighVolReduction:
    @pytest.mark.asyncio
    async def test_high_vol_allows_with_half_size(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.HIGH_VOL,
                vix=28.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is True
        assert result.size_multiplier == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_normal_regime_full_size(self):
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.TRENDING,
                vix=15.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is True
        assert result.size_multiplier == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_mean_reversion_regime_full_size(self):
        """MEAN_REVERSION has no effect in macro_filter — full size."""
        f = _make_filter()
        today = date(2026, 2, 10)

        with _patch_today(today), _patch_earnings(None):
            result = await f.check(
                regime=Regime.MEAN_REVERSION,
                vix=18.0,
                ticker="AAPL",
                spy_intraday_return=0.0,
            )

        assert result.allowed is True
        assert result.size_multiplier == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# get_status diagnostics
# ---------------------------------------------------------------------------


class TestGetStatus:
    def test_get_status_fomc_year_covered_true_for_2026(self):
        f = _make_filter()
        today = date(2026, 5, 1)

        with _patch_today(today):
            status = f.get_status()

        assert status["fomc_year_covered"] is True
        assert 2026 in status["fomc_covered_years"]

    def test_get_status_fomc_today_true_on_known_date(self):
        f = _make_filter()
        fomc_day = date(2026, 1, 28)

        with _patch_today(fomc_day):
            status = f.get_status()

        assert status["fomc_today"] is True

    def test_get_status_fomc_today_false_on_normal_day(self):
        f = _make_filter()
        normal_day = date(2026, 2, 10)

        with _patch_today(normal_day):
            status = f.get_status()

        assert status["fomc_today"] is False

    def test_get_status_fomc_dates_loaded_is_8(self):
        f = _make_filter()
        today = date(2026, 5, 1)

        with _patch_today(today):
            status = f.get_status()

        assert status["fomc_dates_loaded"] == 8


# ---------------------------------------------------------------------------
# Cache and clear_cache
# ---------------------------------------------------------------------------


class TestEarningsCache:
    def test_clear_cache_empties_earnings_cache(self):
        f = _make_filter()
        # Seed the cache directly — bypasses the async path
        f._earnings_cache[("AAPL", "2026-02-10")] = None
        f._earnings_cache[("MSFT", "2026-02-10")] = "2026-02-12"

        assert len(f._earnings_cache) == 2
        f.clear_cache()
        assert len(f._earnings_cache) == 0
