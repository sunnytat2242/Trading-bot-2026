"""Tests for engines.options.monitoring._business_days_held.

Strategy-audit H6 (2026-04-28) replaced the weekday-only counter with a
NYSE-trading-calendar count via core.clock.market_clock.trading_days_between.
This file locks in the contract:
  - same-day or backwards entry returns 0
  - weekends are skipped
  - US market holidays are skipped
  - Friday -> Monday counts 1 (Sat/Sun skipped)
  - count is in trading days, matching the units used by quick_optimize.py
"""

from __future__ import annotations

from datetime import date

from engines.options.monitoring import _business_days_held


def test_same_day_holding_returns_zero():
    d = date(2026, 4, 28)  # Tuesday
    assert _business_days_held(d, d) == 0


def test_backwards_clock_returns_zero():
    later = date(2026, 4, 28)
    earlier = date(2026, 4, 27)
    assert _business_days_held(later, earlier) == 0


def test_one_calendar_day_in_mid_week_counts_one_trading_day():
    # Tuesday -> Wednesday: one trading day held.
    entry = date(2026, 4, 28)
    current = date(2026, 4, 29)
    assert _business_days_held(entry, current) == 1


def test_friday_to_monday_skips_weekend_and_counts_one():
    # Friday -> Monday: Sat/Sun are not trading days, only Monday counts.
    friday = date(2026, 4, 24)
    monday = date(2026, 4, 27)
    assert _business_days_held(friday, monday) == 1


def test_monday_to_friday_counts_four_trading_days():
    # Mon -> Fri inclusive of end: Tue, Wed, Thu, Fri = 4.
    mon = date(2026, 4, 27)
    fri = date(2026, 5, 1)
    assert _business_days_held(mon, fri) == 4


def test_thanksgiving_week_skips_holiday_and_friday_half_day():
    # Wed 2026-11-25 -> Mon 2026-11-30:
    #   Thu 11/26: Thanksgiving (NYSE closed)            -> 0
    #   Fri 11/27: NYSE early close, still a trading day -> 1
    #   Sat 11/28, Sun 11/29: weekend                    -> 0
    #   Mon 11/30: trading day                           -> 1
    # Total = 2 (NOT 3 — pre-fix weekday-only counter would have returned 3).
    wed = date(2026, 11, 25)
    mon = date(2026, 11, 30)
    held = _business_days_held(wed, mon)
    assert held == 2, (
        f"expected 2 trading days (Thanksgiving holiday excluded), got {held}. "
        "If this fails, _business_days_held has regressed to weekday-only counting."
    )


def test_christmas_week_skips_holiday():
    # Wed 2026-12-23 -> Tue 2026-12-29:
    #   Thu 12/24: trading day (Christmas Eve)           -> 1
    #   Fri 12/25: Christmas (NYSE closed)               -> 0
    #   Sat 12/26, Sun 12/27: weekend                    -> 0
    #   Mon 12/28: trading day                           -> 1
    #   Tue 12/29: trading day                           -> 1
    # Total = 3 (NOT 4 — pre-fix weekday-only counter would have returned 4).
    wed = date(2026, 12, 23)
    tue = date(2026, 12, 29)
    held = _business_days_held(wed, tue)
    assert held == 3, (
        f"expected 3 trading days (Christmas holiday excluded), got {held}. "
        "If this fails, _business_days_held has regressed to weekday-only counting."
    )


def test_july_4_2026_is_observed_friday_july_3():
    # July 4 2026 falls on Saturday; NYSE observes the holiday on Friday July 3.
    # Wed 2026-07-01 -> Mon 2026-07-06:
    #   Thu 7/02: trading day                            -> 1
    #   Fri 7/03: Independence Day observed (closed)     -> 0
    #   Sat 7/04, Sun 7/05: weekend                      -> 0
    #   Mon 7/06: trading day                            -> 1
    # Total = 2.
    wed = date(2026, 7, 1)
    mon = date(2026, 7, 6)
    held = _business_days_held(wed, mon)
    assert held == 2, f"expected 2 trading days (July 4 observed Friday excluded), got {held}."
