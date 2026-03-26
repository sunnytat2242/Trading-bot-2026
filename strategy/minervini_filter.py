"""
Minervini Stage 2/Stage 4 trend template (Rule 4).

Stage 2 (bullish/calls):
- Price above 50/150/200 MA
- Proper MA stack (50 > 150 > 200)
- 200 MA trending up 1+ month
- Price 30%+ above 52-week low
- Price within 25% of 52-week high

Stage 4 (bearish/puts) — mirror of Stage 2.

Usage:
    from strategy.minervini_filter import check_stage2, check_stage4
"""

from __future__ import annotations

import logging
import math

from core.models import Bar

logger = logging.getLogger(__name__)

# Minimum bars needed: 252 (for 52-week high/low) + 200 MA warmup
MIN_BARS = 252

# Tolerance for 200 MA slope direction.
# Allows up to 0.5%/month drift before blocking a stage classification.
# Captures stocks where the 200 MA is nearly flat from lingering prior-trend
# momentum (e.g. AMZN +0.3%, BA +0.4%) while still blocking stocks with a
# genuinely contradictory structural trend (>0.5%/month ≈ >6%/yr).
_MA200_SLOPE_TOLERANCE: float = 0.005


def _sma(closes: list[float], period: int) -> float | None:
    """Simple moving average of the last `period` values."""
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def check_stage2(bars: list[Bar]) -> tuple[bool, list[str]]:
    """
    Minervini Stage 2 trend template — bullish (for call entries).

    Returns (passed, failures) where failures is a list of reasons
    the check failed. Empty list means all conditions passed.
    """
    if len(bars) < MIN_BARS:
        return False, [f"insufficient bars: {len(bars)} < {MIN_BARS}"]

    closes = [b.close for b in bars]
    price = closes[-1]

    if any(not math.isfinite(c) for c in closes):
        return False, ["non-finite close values in bar history"]

    ma50 = _sma(closes, 50)
    ma150 = _sma(closes, 150)
    ma200 = _sma(closes, 200)
    if any(v is None or not math.isfinite(v) for v in (ma50, ma150, ma200)):
        return False, ["non-finite moving averages in bar history"]

    # 52-week (252 trading days) high and low
    year_closes = closes[-252:]
    week52_high = max(year_closes)
    week52_low = min(year_closes)

    # 200 MA from ~1 month ago (22 trading days)
    ma200_month_ago = _sma(closes[:-22], 200) if len(closes) >= 222 else ma200

    failures = []

    # 1. Price above all three MAs
    if price <= ma50:
        failures.append(f"price {price:.2f} <= 50 MA {ma50:.2f}")
    if price <= ma150:
        failures.append(f"price {price:.2f} <= 150 MA {ma150:.2f}")
    if price <= ma200:
        failures.append(f"price {price:.2f} <= 200 MA {ma200:.2f}")

    # 2. Proper MA stack: 50 > 150 > 200
    if ma50 <= ma150:
        failures.append(f"50 MA {ma50:.2f} <= 150 MA {ma150:.2f}")
    if ma150 <= ma200:
        failures.append(f"150 MA {ma150:.2f} <= 200 MA {ma200:.2f}")

    # 3. 200 MA not declining too fast (allow up to 0.5%/month residual slope)
    if ma200 < ma200_month_ago * (1 - _MA200_SLOPE_TOLERANCE):
        failures.append(
            f"200 MA declining: {ma200:.2f} < {ma200_month_ago:.2f} × {1 - _MA200_SLOPE_TOLERANCE:.3f} (1mo ago)"
        )

    # 4. Price at least 30% above 52-week low
    pct_above_low = (price - week52_low) / week52_low if week52_low > 0 else 0
    if pct_above_low < 0.30:
        failures.append(f"price only {pct_above_low:.1%} above 52w low {week52_low:.2f} (need 30%)")

    # 5. Price within 25% of 52-week high
    pct_below_high = (week52_high - price) / week52_high if week52_high > 0 else 0
    if pct_below_high > 0.25:
        failures.append(f"price {pct_below_high:.1%} below 52w high {week52_high:.2f} (max 25%)")

    passed = len(failures) == 0
    if passed:
        logger.debug(
            f"Stage 2 PASS: price={price:.2f} ma50={ma50:.2f} ma150={ma150:.2f} ma200={ma200:.2f}"
        )
    else:
        logger.debug(f"Stage 2 FAIL: {failures}")

    return passed, failures


def check_stage4(bars: list[Bar]) -> tuple[bool, list[str]]:
    """
    Minervini Stage 4 trend template — bearish (for put entries).

    Mirror of Stage 2: price below MAs, inverted stack, 200 MA trending down.
    """
    if len(bars) < MIN_BARS:
        return False, [f"insufficient bars: {len(bars)} < {MIN_BARS}"]

    closes = [b.close for b in bars]
    price = closes[-1]

    if any(not math.isfinite(c) for c in closes):
        return False, ["non-finite close values in bar history"]

    ma50 = _sma(closes, 50)
    ma150 = _sma(closes, 150)
    ma200 = _sma(closes, 200)
    if any(v is None or not math.isfinite(v) for v in (ma50, ma150, ma200)):
        return False, ["non-finite moving averages in bar history"]

    year_closes = closes[-252:]
    week52_high = max(year_closes)
    week52_low = min(year_closes)

    ma200_month_ago = _sma(closes[:-22], 200) if len(closes) >= 222 else ma200

    failures = []

    # 1. Price below all three MAs
    if price >= ma50:
        failures.append(f"price {price:.2f} >= 50 MA {ma50:.2f}")
    if price >= ma150:
        failures.append(f"price {price:.2f} >= 150 MA {ma150:.2f}")
    if price >= ma200:
        failures.append(f"price {price:.2f} >= 200 MA {ma200:.2f}")

    # 2. Inverted MA stack: 50 < 150 < 200
    if ma50 >= ma150:
        failures.append(f"50 MA {ma50:.2f} >= 150 MA {ma150:.2f}")
    if ma150 >= ma200:
        failures.append(f"150 MA {ma150:.2f} >= 200 MA {ma200:.2f}")

    # 3. 200 MA not rising too fast (allow up to 0.5%/month residual slope)
    if ma200 > ma200_month_ago * (1 + _MA200_SLOPE_TOLERANCE):
        failures.append(
            f"200 MA rising: {ma200:.2f} > {ma200_month_ago:.2f} × {1 + _MA200_SLOPE_TOLERANCE:.3f} (1mo ago)"
        )

    # 4. Price within 30% of 52-week low (close to lows)
    pct_above_low = (price - week52_low) / week52_low if week52_low > 0 else 0
    if pct_above_low > 0.30:
        failures.append(f"price {pct_above_low:.1%} above 52w low (need within 30%)")

    # 5. Price at least 25% below 52-week high
    pct_below_high = (week52_high - price) / week52_high if week52_high > 0 else 0
    if pct_below_high < 0.25:
        failures.append(f"price only {pct_below_high:.1%} below 52w high (need 25%+)")

    passed = len(failures) == 0
    if passed:
        logger.debug(f"Stage 4 PASS: price={price:.2f}")
    else:
        logger.debug(f"Stage 4 FAIL: {failures}")

    return passed, failures
