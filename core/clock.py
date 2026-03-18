"""
Market clock — trading calendar, session boundaries, time utilities.

All internal times are UTC. Conversion to Eastern happens only here.

Uses exchange_calendars library for accurate NYSE schedule (holidays,
early closes, half-days). Falls back to hardcoded sets if unavailable.
Learned from ThetaGang — hardcoded holidays missed = trading on closed days.

Usage:
    from core.clock import market_clock

    if market_clock.is_market_open():
        ...
    if market_clock.is_no_trade_zone():
        ...
"""

from __future__ import annotations

import logging
from datetime import datetime, date, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
from config.settings import settings

logger = logging.getLogger(__name__)

# ---- Exchange calendar (primary source) ----
_NYSE_CAL = None
_USE_XCALS: Optional[bool] = None


def _get_nyse_calendar():
    """
    Lazily initialize exchange_calendars.

    Import-time initialization can block startup, so only load the calendar
    when a clock method actually needs it.
    """
    global _NYSE_CAL, _USE_XCALS

    if _USE_XCALS is False:
        return None
    if _NYSE_CAL is not None:
        return _NYSE_CAL

    try:
        import exchange_calendars as xcals

        _NYSE_CAL = xcals.get_calendar("XNYS")
        _USE_XCALS = True
        logger.info("exchange_calendars loaded — using NYSE calendar for holidays/early closes")
        return _NYSE_CAL
    except ImportError:
        _USE_XCALS = False
        logger.warning("exchange_calendars not installed — using hardcoded holiday sets (update annually!)")
        return None
    except Exception as e:
        _USE_XCALS = False
        logger.warning(f"exchange_calendars unavailable at runtime ({e}) — using hardcoded holiday sets")
        return None

# ---- Fallback: hardcoded holidays (used when exchange_calendars unavailable) ----
# US market holidays through 2027 (NYSE/NASDAQ)
# Source: NYSE holiday calendar
# Update annually before January
_HOLIDAYS: set[date] = {
    # 2025
    date(2025, 1, 1), date(2025, 1, 20), date(2025, 2, 17),
    date(2025, 4, 18), date(2025, 5, 26), date(2025, 6, 19),
    date(2025, 7, 4), date(2025, 9, 1), date(2025, 11, 27),
    date(2025, 12, 25),
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
}

# Early close days (1:00 PM ET)
_EARLY_CLOSE: set[date] = {
    date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
    date(2026, 7, 2), date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
}

ET = ZoneInfo("US/Eastern")
UTC = ZoneInfo("UTC")

MARKET_OPEN = time(9, 30)    # 9:30 AM ET
MARKET_CLOSE = time(16, 0)   # 4:00 PM ET
EARLY_CLOSE = time(13, 0)    # 1:00 PM ET


class MarketClock:
    """
    Market-aware clock for trading decisions.

    All methods accept an optional `now` parameter for testing.
    In production, they use the current UTC time.
    """

    def __init__(
        self,
        no_trade_open_min: int = 30,
        no_trade_close_min: int = 15,
    ):
        self.no_trade_open_min = no_trade_open_min
        self.no_trade_close_min = no_trade_close_min

    def now_utc(self) -> datetime:
        return datetime.now(UTC)

    def now_et(self) -> datetime:
        return datetime.now(ET)

    def to_et(self, dt: datetime) -> datetime:
        return dt.astimezone(ET)

    def to_utc(self, dt: datetime) -> datetime:
        return dt.astimezone(UTC)

    def today_et(self) -> date:
        return self.now_et().date()

    # ---- Market session checks ----

    def is_holiday(self, d: Optional[date] = None) -> bool:
        d = d or self.today_et()
        nyse_cal = _get_nyse_calendar()
        if nyse_cal is not None:
            ts = pd.Timestamp(d)
            # is_session returns False for weekends too, so check weekday first
            if d.weekday() >= 5:
                return False  # weekends aren't "holidays"
            return not nyse_cal.is_session(ts)
        return d in _HOLIDAYS

    def is_weekend(self, d: Optional[date] = None) -> bool:
        d = d or self.today_et()
        return d.weekday() >= 5  # Saturday=5, Sunday=6

    def is_trading_day(self, d: Optional[date] = None) -> bool:
        d = d or self.today_et()
        nyse_cal = _get_nyse_calendar()
        if nyse_cal is not None:
            try:
                return nyse_cal.is_session(pd.Timestamp(d))
            except Exception:
                pass  # fall through to manual check
        return not self.is_weekend(d) and not self.is_holiday(d)

    def is_early_close(self, d: Optional[date] = None) -> bool:
        d = d or self.today_et()
        nyse_cal = _get_nyse_calendar()
        if nyse_cal is not None:
            try:
                ts = pd.Timestamp(d)
                if not nyse_cal.is_session(ts):
                    return False
                close_time = nyse_cal.session_close(ts)
                # Normal close is 16:00 ET (21:00 UTC in winter, 20:00 UTC in summer)
                # Early close is 13:00 ET — check if close hour in ET is before 16
                close_et = close_time.tz_convert(ET)
                return close_et.hour < 16
            except Exception:
                pass  # fall through to manual check
        return d in _EARLY_CLOSE

    def market_close_time(self, d: Optional[date] = None) -> time:
        d = d or self.today_et()
        nyse_cal = _get_nyse_calendar()
        if nyse_cal is not None:
            try:
                ts = pd.Timestamp(d)
                if nyse_cal.is_session(ts):
                    close_time = nyse_cal.session_close(ts)
                    close_et = close_time.tz_convert(ET)
                    return time(close_et.hour, close_et.minute)
            except Exception:
                pass
        return EARLY_CLOSE if self.is_early_close(d) else MARKET_CLOSE

    def is_market_open(self, now: Optional[datetime] = None) -> bool:
        """True if market is currently in session."""
        now = now or self.now_et()
        now_et = self.to_et(now)
        d = now_et.date()

        if not self.is_trading_day(d):
            return False

        t = now_et.time()
        close = self.market_close_time(d)
        return MARKET_OPEN <= t < close

    def is_pre_market(self, now: Optional[datetime] = None) -> bool:
        """True during pre-market window (8:00-9:30 AM ET)."""
        now = now or self.now_et()
        now_et = self.to_et(now)
        t = now_et.time()
        return (
            self.is_trading_day(now_et.date())
            and time(8, 0) <= t < MARKET_OPEN
        )

    def is_first_n_minutes(self, now: Optional[datetime] = None) -> bool:
        """True during no-trade zone after open (Rule 7)."""
        now = now or self.now_et()
        now_et = self.to_et(now)
        t = now_et.time()

        if not self.is_market_open(now):
            return False

        total_min = MARKET_OPEN.hour * 60 + MARKET_OPEN.minute + self.no_trade_open_min
        cutoff = time(total_min // 60, total_min % 60)
        return MARKET_OPEN <= t < cutoff

    def is_last_n_minutes(self, now: Optional[datetime] = None) -> bool:
        """True during no-trade zone before close (Rule 7)."""
        now = now or self.now_et()
        now_et = self.to_et(now)
        t = now_et.time()

        if not self.is_market_open(now):
            return False

        close = self.market_close_time(now_et.date())
        cutoff_min = (close.hour * 60 + close.minute) - self.no_trade_close_min
        cutoff = time(cutoff_min // 60, cutoff_min % 60)
        if settings.is_paper and getattr(settings, "paper_test_ignore_close_window", False):
            return False
        return t >= cutoff

    def is_no_trade_zone(self, now: Optional[datetime] = None) -> bool:
        """True if in first 30 min or last 15 min — no new entries."""
        return self.is_first_n_minutes(now) or self.is_last_n_minutes(now)

    def is_tradeable(self, now: Optional[datetime] = None) -> bool:
        """True if market is open AND not in a no-trade zone."""
        return self.is_market_open(now) and not self.is_no_trade_zone(now)

    # ---- Business day arithmetic ----

    def next_trading_day(self, d: Optional[date] = None) -> date:
        """Next market-open day after d."""
        d = d or self.today_et()
        candidate = d + timedelta(days=1)
        while not self.is_trading_day(candidate):
            candidate += timedelta(days=1)
        return candidate

    def prev_trading_day(self, d: Optional[date] = None) -> date:
        """Most recent market-open day before d."""
        d = d or self.today_et()
        candidate = d - timedelta(days=1)
        while not self.is_trading_day(candidate):
            candidate -= timedelta(days=1)
        return candidate

    def trading_days_between(self, start: date, end: date) -> int:
        """Count trading days in range [start, end) exclusive of end."""
        count = 0
        d = start
        while d < end:
            if self.is_trading_day(d):
                count += 1
            d += timedelta(days=1)
        return count

    def rolling_trading_days(self, n: int, from_date: Optional[date] = None) -> date:
        """Return the date N trading days ago."""
        d = from_date or self.today_et()
        count = 0
        while count < n:
            d -= timedelta(days=1)
            if self.is_trading_day(d):
                count += 1
        return d

    # ---- Session timing ----

    def minutes_since_open(self, now: Optional[datetime] = None) -> int:
        """Minutes elapsed since market open. Returns -1 if market closed."""
        if not self.is_market_open(now):
            return -1
        now = now or self.now_et()
        now_et = self.to_et(now)
        open_dt = now_et.replace(
            hour=MARKET_OPEN.hour,
            minute=MARKET_OPEN.minute,
            second=0,
            microsecond=0,
        )
        return int((now_et - open_dt).total_seconds() / 60)

    def minutes_until_close(self, now: Optional[datetime] = None) -> int:
        """Minutes remaining until market close. Returns -1 if market closed."""
        if not self.is_market_open(now):
            return -1
        now = now or self.now_et()
        now_et = self.to_et(now)
        close_t = self.market_close_time(now_et.date())
        close_dt = now_et.replace(
            hour=close_t.hour,
            minute=close_t.minute,
            second=0,
            microsecond=0,
        )
        return int((close_dt - now_et).total_seconds() / 60)

    def next_market_open(self, now: Optional[datetime] = None) -> datetime:
        """Datetime of the next market open (ET)."""
        now = now or self.now_et()
        now_et = self.to_et(now)
        d = now_et.date()

        # If before open today and it's a trading day, open is today
        if self.is_trading_day(d) and now_et.time() < MARKET_OPEN:
            return now_et.replace(
                hour=MARKET_OPEN.hour,
                minute=MARKET_OPEN.minute,
                second=0,
                microsecond=0,
            )

        # Otherwise, next trading day
        d = self.next_trading_day(d)
        return datetime(
            d.year, d.month, d.day,
            MARKET_OPEN.hour, MARKET_OPEN.minute,
            tzinfo=ET,
        )


# ---- Singleton ----
market_clock = MarketClock()
