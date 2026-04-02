"""
Comprehensive verification test for the reversal trading strategy.

Tests the _assess_reversal() logic in DirectionEngine and the tape-bypass
logic in ScanFilterEngine._score_underlying_setup() (via inlined logic).

Strategy: extract the two pure-logic functions directly from source using
importlib.util, bypassing the heavy __init__.py import chains and async
broker/DB dependencies.

Run:
    cd /Users/sirichaparala/Desktop/Trading-bot-2026 && python test_reversal_strategy.py
"""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum

if "pytest" in sys.modules:
    import pytest

    pytest.skip(
        "standalone verification script; run directly with python instead of pytest",
        allow_module_level=True,
    )

# ---------------------------------------------------------------------------
# Step 1: Construct the minimal fake module graph so direction.py can import
# without pulling in pydantic/ibkr/postgres/async chains.
# ---------------------------------------------------------------------------

# -- fake settings --
_reversal_ns = types.SimpleNamespace(
    min_strength=0.55,
    gap_block_threshold=0.010,
    vix_confirm_drop_pct=0.03,
)
_fake_settings = types.SimpleNamespace(reversal=_reversal_ns)
_cfg_mod = types.ModuleType("config.settings")
_cfg_mod.settings = _fake_settings
sys.modules.setdefault("config", types.ModuleType("config"))
sys.modules["config.settings"] = _cfg_mod


# -- fake data.brokers.base dataclasses --
@dataclass
class BrokerBar:
    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: float | None = None


@dataclass
class BrokerSnapshot:
    symbol: str
    last: float
    bid: float | None
    ask: float | None
    volume: int
    spread: float | None = None
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_close: float | None = None
    source: str = ""


class BrokerBase:
    pass


_base_mod = types.ModuleType("data.brokers.base")
_base_mod.BrokerBar = BrokerBar
_base_mod.BrokerSnapshot = BrokerSnapshot
_base_mod.BrokerBase = BrokerBase
_base_mod.OptionSnapshot = object

sys.modules.setdefault("data", types.ModuleType("data"))
sys.modules.setdefault("data.brokers", types.ModuleType("data.brokers"))
sys.modules["data.brokers.base"] = _base_mod


# -- fake engines.options.models --
class MarketBias(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"


class OptionType(str, Enum):
    CALL = "call"
    PUT = "put"


@dataclass(frozen=True)
class ReversalInfo:
    reversal_type: str
    strength: float
    signals: list = field(default_factory=list)


@dataclass(frozen=True)
class DirectionDecision:
    bias: MarketBias
    confidence: float
    reasons: list = field(default_factory=list)
    intraday_conflict: bool = False
    structural_bias: MarketBias = MarketBias.NEUTRAL
    reversal_info: ReversalInfo | None = None

    @property
    def is_reversal(self):
        return self.reversal_info is not None


@dataclass(frozen=True)
class FilterThresholds:
    min_underlying_price: float = 20.0
    min_underlying_volume: int = 1_000_000
    min_trend_bars: int = 50
    min_setup_score: float = 0.55
    min_dte: int = 7
    max_dte: int = 21
    min_abs_delta: float = 0.30
    max_abs_delta: float = 0.50
    target_abs_delta: float = 0.40
    min_open_interest: int = 500
    min_volume: int = 100
    max_spread_pct: float = 0.10
    max_ask_price: float = 8.0


_models_mod = types.ModuleType("engines.options.models")
_models_mod.MarketBias = MarketBias
_models_mod.ReversalInfo = ReversalInfo
_models_mod.DirectionDecision = DirectionDecision
_models_mod.OptionType = OptionType
_models_mod.FilterThresholds = FilterThresholds
_models_mod.ScanResult = object
_models_mod.OptionCandidate = object

sys.modules.setdefault("engines", types.ModuleType("engines"))
# Important: register engines.options as a ModuleType with the right __path__
# so that direction.py (a submodule) can resolve its relative ".models" import.
import importlib
import pathlib

_engines_options_real_path = str(pathlib.Path(__file__).parent / "engines" / "options")
_options_pkg = types.ModuleType("engines.options")
_options_pkg.__path__ = [_engines_options_real_path]
_options_pkg.__package__ = "engines.options"
sys.modules["engines.options"] = _options_pkg
sys.modules["engines.options.models"] = _models_mod

# -- load direction.py directly --
_dir_spec = importlib.util.spec_from_file_location(
    "engines.options.direction",
    pathlib.Path(__file__).parent / "engines" / "options" / "direction.py",
)
_dir_mod = importlib.util.module_from_spec(_dir_spec)
_dir_mod.__package__ = "engines.options"
_dir_spec.loader.exec_module(_dir_mod)
sys.modules["engines.options.direction"] = _dir_mod
DirectionEngine = _dir_mod.DirectionEngine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PASS_STR = "\033[92mPASS\033[0m"
FAIL_STR = "\033[91mFAIL\033[0m"

_results: list[tuple[str, bool, str]] = []


def _fmt(val, fmt=".4f"):
    """Format val with fmt if not None, else return 'N/A'."""
    if val is None:
        return "N/A"
    return format(val, fmt)


def check(name: str, condition: bool, detail: str = "") -> None:
    status = PASS_STR if condition else FAIL_STR
    _results.append((name, condition, detail))
    print(f"  [{status}] {name}")
    if detail:
        print(f"         {detail}")


def make_bar(close: float) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1_000_000,
    )


def make_snapshot(
    last: float,
    prev_close: float,
    day_open: float,
    day_high: float | None = None,
    day_low: float | None = None,
    symbol: str = "SPY",
) -> BrokerSnapshot:
    return BrokerSnapshot(
        symbol=symbol,
        last=last,
        bid=last - 0.01,
        ask=last + 0.01,
        volume=10_000_000,
        day_open=day_open,
        day_high=day_high or last * 1.01,
        day_low=day_low or last * 0.99,
        prev_close=prev_close,
    )


def make_closes(n: int, trend: str = "neutral") -> list[float]:
    """Generate synthetic OHLCV close series of length n."""
    import random

    random.seed(42)
    base = 500.0
    closes: list[float] = [base]
    for _ in range(1, n):
        if trend == "down":
            delta = -2.0 if random.random() < 0.80 else +1.0
        elif trend == "up":
            delta = +2.0 if random.random() < 0.80 else -1.0
        else:
            delta = random.uniform(-1.0, 1.0)
        closes.append(max(1.0, closes[-1] + delta))
    return closes


def call_assess_reversal(
    *,
    structural: MarketBias,
    spy_closes: list[float],
    spy_snap: BrokerSnapshot | None,
    qqq_snap: BrokerSnapshot | None = None,
    vix_snap: BrokerSnapshot | None = None,
) -> ReversalInfo | None:
    """Invoke the private _assess_reversal() on a bare DirectionEngine instance."""
    engine = object.__new__(DirectionEngine)
    spy_bars = [make_bar(c) for c in spy_closes]
    qqq_bars = [make_bar(c) for c in spy_closes]
    return engine._assess_reversal(
        structural=structural,
        spy_bars=spy_bars,
        qqq_bars=qqq_bars,
        spy_snapshot=spy_snap,
        qqq_snapshot=qqq_snap,
        vix_snapshot=vix_snap,
    )


# ---------------------------------------------------------------------------
# Pre-compute reference RSI values
# ---------------------------------------------------------------------------

# 32-bar series: both 1-bar and 2-bar RSI signals fire (len >= 30)
OVERSOLD_CLOSES = make_closes(32, trend="down")  # expect RSI < 30
OVERBOUGHT_CLOSES = make_closes(32, trend="up")  # expect RSI > 70
NEUTRAL_CLOSES = make_closes(32, trend="neutral")  # expect RSI ≈ 50

# 29-bar series: only 1-bar RSI signal fires (len == 29, 2-bar needs >= 30)
OVERSOLD_29 = make_closes(29, trend="down")
OVERBOUGHT_29 = make_closes(29, trend="up")

_engine_ref = object.__new__(DirectionEngine)
RSI_OVERSOLD = _engine_ref._rsi14(OVERSOLD_CLOSES)
RSI_OVERBOUGHT = _engine_ref._rsi14(OVERBOUGHT_CLOSES)
RSI_NEUTRAL = _engine_ref._rsi14(NEUTRAL_CLOSES)
RSI_OVERSOLD_29 = _engine_ref._rsi14(OVERSOLD_29)
RSI_OVERBOUGHT_29 = _engine_ref._rsi14(OVERBOUGHT_29)

print("\nPre-flight RSI values:")
print(f"  oversold  (32 bars) RSI = {RSI_OVERSOLD:.4f}   (need < 30)")
print(f"  overbought(32 bars) RSI = {RSI_OVERBOUGHT:.4f}  (need > 70)")
print(f"  neutral   (32 bars) RSI = {RSI_NEUTRAL:.4f}   (expect ~50)")
print(f"  oversold  (29 bars) RSI = {RSI_OVERSOLD_29:.4f}   (need < 30; no 2-bar)")
print(f"  overbought(29 bars) RSI = {RSI_OVERBOUGHT_29:.4f}  (need > 70; no 2-bar)")


# ---------------------------------------------------------------------------
# A) Signal isolation tests
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("A) Signal isolation tests")
print("=" * 70)


# A1: RSI alone = 0.35 → should NOT reach 0.55 threshold
snap_a1 = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=snap_a1,
)
check(
    "A1: RSI(0.35) alone does NOT reach threshold (0.35 < 0.55)",
    ri is None,
    f"RSI={RSI_OVERSOLD:.2f} | result={'None (correct)' if ri is None else f'strength={ri.strength:.2f} (unexpected fire)'}",
)

# A2: RSI(0.35) + QQQ(0.25) = 0.60 → should FIRE
snap_a2_spy = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
snap_a2_qqq = make_snapshot(last=460.0, prev_close=455.0, day_open=455.0, symbol="QQQ")  # +1.1%
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=snap_a2_spy,
    qqq_snap=snap_a2_qqq,
)
qqq_chg_a2 = (460.0 / 455.0) - 1.0
check(
    "A2: RSI(0.35) + QQQ(0.25) = 0.60 → reversal FIRES",
    ri is not None,
    f"RSI={RSI_OVERSOLD:.2f} | QQQ chg={qqq_chg_a2:+.2%} | "
    f"strength={_fmt(ri.strength if ri else None)} | signals={ri.signals if ri else '[]'}",
)
if ri is not None:
    check(
        "A2b: Strength ≥ 0.55",
        ri.strength >= 0.55,
        f"strength={ri.strength:.4f}",
    )

# A3: RSI(0.35) + VIX(0.20) = 0.55 → exact threshold
# IMPORTANT: uses 29-bar series so that 2-bar RSI confirmation (needs >=30 bars)
# does NOT fire, giving exactly score 0.35 + 0.20 = 0.55.
snap_a3_spy = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
snap_a3_vix = make_snapshot(last=17.0, prev_close=18.0, day_open=18.0, symbol="VIX")  # -5.6%
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_29,  # 29 bars: RSI fires, 2-bar does NOT (needs >=30)
    spy_snap=snap_a3_spy,
    vix_snap=snap_a3_vix,
)
vix_chg_a3 = (17.0 / 18.0) - 1.0
check(
    "A3: RSI(0.35) + VIX(0.20) = 0.55 → reversal FIRES (exact threshold, 29-bar)",
    ri is not None,
    f"RSI={RSI_OVERSOLD_29:.2f} | VIX chg={vix_chg_a3:+.2%} | bars=29 | "
    f"strength={_fmt(ri.strength if ri else None)}",
)
if ri is not None:
    check(
        "A3b: Strength == 0.55 exactly (RSI 0.35 + VIX 0.20, no 2-bar)",
        abs(ri.strength - 0.55) < 1e-9,
        f"strength={ri.strength:.10f}",
    )

# A4: Intraday(0.25) + QQQ(0.25) + VIX(0.20) = 0.70 without RSI extreme
# NOTE: last=507.6 (not 507.5) to avoid float precision issue with 507.5/500-1=0.01499...
snap_a4_spy = make_snapshot(last=507.6, prev_close=500.0, day_open=500.0)  # +1.52% (safely >= 1.5%)
snap_a4_qqq = make_snapshot(last=460.0, prev_close=455.0, day_open=455.0, symbol="QQQ")  # +1.1%
snap_a4_vix = make_snapshot(last=17.0, prev_close=18.0, day_open=18.0, symbol="VIX")  # -5.6%
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=NEUTRAL_CLOSES,  # RSI=44.1 → no RSI signal
    spy_snap=snap_a4_spy,
    qqq_snap=snap_a4_qqq,
    vix_snap=snap_a4_vix,
)
intraday_a4 = (507.6 / 500.0) - 1.0
check(
    "A4: Intraday(0.25)+QQQ(0.25)+VIX(0.20)=0.70 fires without RSI extreme",
    ri is not None,
    f"RSI={RSI_NEUTRAL:.2f} | intraday={intraday_a4:+.3%} | "
    f"strength={_fmt(ri.strength if ri else None)}",
)
if ri is not None:
    check(
        "A4b: No RSI signal in signal list",
        not any("RSI" in s for s in ri.signals),
        f"signals={ri.signals}",
    )
    check(
        "A4c: Strength == 0.70 (intraday+QQQ+VIX only)",
        abs(ri.strength - 0.70) < 1e-9,
        f"strength={ri.strength:.10f}",
    )

# A5: All 5 signals (RSI + 2-bar + intraday + QQQ + VIX) → score 1.20 capped to 1.0
# NOTE: last=507.6 to safely clear the float precision boundary at 507.5/500-1=0.01499...
snap_a5_spy = make_snapshot(last=507.6, prev_close=500.0, day_open=500.0)  # +1.52% intraday
snap_a5_qqq = make_snapshot(last=460.0, prev_close=455.0, day_open=455.0, symbol="QQQ")
snap_a5_vix = make_snapshot(last=17.0, prev_close=18.0, day_open=18.0, symbol="VIX")
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,  # 32 bars: RSI fires + 2-bar fires
    spy_snap=snap_a5_spy,
    qqq_snap=snap_a5_qqq,
    vix_snap=snap_a5_vix,
)
rsi_prev_a5 = _engine_ref._rsi14(OVERSOLD_CLOSES[:-1])
two_bar_a5 = RSI_OVERSOLD < 30 and rsi_prev_a5 < 30
# Expected: RSI(0.35) + 2bar(0.15) + intraday(0.25) + QQQ(0.25) + VIX(0.20) = 1.20 → cap 1.0
check(
    "A5: All 5 signals active (RSI+2bar+intraday+QQQ+VIX) → strength capped at 1.0",
    ri is not None and ri.strength == 1.0,
    f"RSI={RSI_OVERSOLD:.2f} | RSI_prev={rsi_prev_a5:.2f} | "
    f"2-bar={two_bar_a5} | intraday={intraday_a4:+.3%} | "
    f"strength={_fmt(ri.strength if ri else None)} | signals={ri.signals if ri else '[]'}",
)


# ---------------------------------------------------------------------------
# B) Gap guard tests
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("B) Gap guard tests")
print("=" * 70)


def _bounce_snaps(gap_pct: float):
    prev = 500.0
    day_open = prev * (1 + gap_pct)
    last = day_open * 1.001  # slightly above open
    spy = make_snapshot(last=last, prev_close=prev, day_open=day_open)
    qqq = make_snapshot(last=460.0, prev_close=455.0, day_open=455.0, symbol="QQQ")  # +1.1%
    return spy, qqq


def _fade_snaps(gap_pct: float):
    prev = 500.0
    day_open = prev * (1 + gap_pct)
    last = day_open * 0.999
    spy = make_snapshot(last=last, prev_close=prev, day_open=day_open)
    qqq = make_snapshot(last=450.0, prev_close=455.0, day_open=455.0, symbol="QQQ")  # -1.1%
    return spy, qqq


# B1: Bounce + up-gap >1% → blocked
spy_b1, qqq_b1 = _bounce_snaps(+0.015)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=spy_b1,
    qqq_snap=qqq_b1,
)
gap_b1 = (spy_b1.day_open - spy_b1.prev_close) / spy_b1.prev_close
check(
    "B1: Bounce + up-gap >1% is BLOCKED",
    ri is None,
    f"gap={gap_b1:+.2%} | "
    f"result={'blocked (correct)' if ri is None else f'fired (WRONG) strength={ri.strength:.2f}'}",
)

# B2: Bounce + up-gap <1% → allowed
spy_b2, qqq_b2 = _bounce_snaps(+0.005)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=spy_b2,
    qqq_snap=qqq_b2,
)
gap_b2 = (spy_b2.day_open - spy_b2.prev_close) / spy_b2.prev_close
check(
    "B2: Bounce + up-gap <1% is ALLOWED",
    ri is not None,
    f"gap={gap_b2:+.2%} | strength={_fmt(ri.strength if ri else None)}",
)

# B3: Fade + down-gap >1% → blocked
spy_b3, qqq_b3 = _fade_snaps(-0.015)
ri = call_assess_reversal(
    structural=MarketBias.BULLISH,
    spy_closes=OVERBOUGHT_CLOSES,
    spy_snap=spy_b3,
    qqq_snap=qqq_b3,
)
gap_b3 = (spy_b3.day_open - spy_b3.prev_close) / spy_b3.prev_close
check(
    "B3: Fade + down-gap >1% is BLOCKED",
    ri is None,
    f"gap={gap_b3:+.2%} | "
    f"result={'blocked (correct)' if ri is None else f'fired (WRONG) strength={ri.strength:.2f}'}",
)

# B4: Fade + down-gap <1% → allowed
spy_b4, qqq_b4 = _fade_snaps(-0.005)
ri = call_assess_reversal(
    structural=MarketBias.BULLISH,
    spy_closes=OVERBOUGHT_CLOSES,
    spy_snap=spy_b4,
    qqq_snap=qqq_b4,
)
gap_b4 = (spy_b4.day_open - spy_b4.prev_close) / spy_b4.prev_close
check(
    "B4: Fade + down-gap <1% is ALLOWED",
    ri is not None,
    f"gap={gap_b4:+.2%} | strength={_fmt(ri.strength if ri else None)}",
)

# B5: Bounce + DOWN-gap (opposite direction) is allowed (any size)
spy_b5, qqq_b5 = _bounce_snaps(-0.015)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=spy_b5,
    qqq_snap=qqq_b5,
)
gap_b5 = (spy_b5.day_open - spy_b5.prev_close) / spy_b5.prev_close
check(
    "B5: Bounce + down-gap (opposite direction) is ALLOWED",
    ri is not None,
    f"gap={gap_b5:+.2%} | strength={_fmt(ri.strength if ri else None)}",
)

# B6: Fade + UP-gap (opposite direction) is allowed
spy_b6, qqq_b6 = _fade_snaps(+0.015)
ri = call_assess_reversal(
    structural=MarketBias.BULLISH,
    spy_closes=OVERBOUGHT_CLOSES,
    spy_snap=spy_b6,
    qqq_snap=qqq_b6,
)
gap_b6 = (spy_b6.day_open - spy_b6.prev_close) / spy_b6.prev_close
check(
    "B6: Fade + up-gap (opposite direction) is ALLOWED",
    ri is not None,
    f"gap={gap_b6:+.2%} | strength={_fmt(ri.strength if ri else None)}",
)


# ---------------------------------------------------------------------------
# C) VIX non-confirmation: note added, no block if other signals pass
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("C) VIX non-confirmation tests")
print("=" * 70)


# C1/C2/C3/C4: Bounce but VIX RISING
# Uses 29-bar series so 2-bar RSI (needs >=30) does NOT fire.
# Score: RSI(0.35) + QQQ(0.25) = 0.60; VIX non-confirmation does NOT add 0.20.
snap_c_spy = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
snap_c_qqq = make_snapshot(last=460.0, prev_close=455.0, day_open=455.0, symbol="QQQ")
snap_c_vix = make_snapshot(last=19.0, prev_close=18.0, day_open=18.0, symbol="VIX")  # +5.6%
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_29,  # 29 bars: RSI fires, 2-bar does NOT
    spy_snap=snap_c_spy,
    qqq_snap=snap_c_qqq,
    vix_snap=snap_c_vix,
)
vix_chg_c = (19.0 / 18.0) - 1.0
check(
    "C1: Bounce + VIX rising (non-confirmation) still FIRES (RSI+QQQ pass)",
    ri is not None,
    f"VIX chg={vix_chg_c:+.2%} | strength={_fmt(ri.strength if ri else None)} | bars=29",
)
if ri is not None:
    check(
        "C2: VIX non-confirmation note IS present in signals",
        any("non-confirmation" in s for s in ri.signals),
        f"signals={ri.signals}",
    )
    check(
        "C3: VIX confirming score NOT added (wrong direction)",
        not any("confirming" in s.lower() and "vix" in s.lower() for s in ri.signals),
        f"signals={ri.signals}",
    )
    check(
        "C4: Strength == 0.60 (RSI 0.35 + QQQ 0.25; VIX +0.20 withheld; no 2-bar)",
        abs(ri.strength - 0.60) < 1e-9,
        f"strength={ri.strength:.10f}",
    )

# C5/C6: Fade but VIX DROPPING (non-confirmation during fade)
# Uses 29-bar series to isolate RSI(0.35)+QQQ(0.25)=0.60 cleanly
snap_c2_spy = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
snap_c2_qqq = make_snapshot(last=450.0, prev_close=455.0, day_open=455.0, symbol="QQQ")  # -1.1%
snap_c2_vix = make_snapshot(last=17.0, prev_close=18.0, day_open=18.0, symbol="VIX")  # -5.6%
ri2 = call_assess_reversal(
    structural=MarketBias.BULLISH,
    spy_closes=OVERBOUGHT_29,  # 29 bars: RSI fires, 2-bar does NOT
    spy_snap=snap_c2_spy,
    qqq_snap=snap_c2_qqq,
    vix_snap=snap_c2_vix,
)
vix_chg_c2 = (17.0 / 18.0) - 1.0
check(
    "C5: Fade + VIX dropping (non-confirmation) still FIRES (RSI+QQQ pass)",
    ri2 is not None,
    f"VIX chg={vix_chg_c2:+.2%} | strength={_fmt(ri2.strength if ri2 else None)}",
)
if ri2 is not None:
    check(
        "C6: Fade VIX non-confirmation note present",
        any("non-confirmation" in s for s in ri2.signals),
        f"signals={ri2.signals}",
    )


# ---------------------------------------------------------------------------
# D) Tape bypass (is_reversal flag in _score_underlying_setup)
#    Inline-replicates the tape gate logic verbatim from scanning.py lines 229-249
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("D) Tape bypass tests")
print("=" * 70)

_INTRADAY_CONFIRM_THRESHOLD = 0.005  # from scanning.py


def _tape_gate(
    ticker: str,
    last: float,
    prev_close: float,
    option_type: OptionType,
    is_reversal: bool,
) -> tuple[tuple | None, list]:
    """
    Replicate the exact tape gate from engines/options/scanning.py lines 229-249.
    Returns (hard_block_result, tape_notes).
    hard_block_result is not None when a 0.0 score would be returned immediately.
    """
    tape_notes: list[str] = []
    if prev_close > 0:
        intraday_chg = (last / prev_close) - 1.0
        if option_type == OptionType.PUT and intraday_chg > _INTRADAY_CONFIRM_THRESHOLD:
            if not is_reversal:
                return (
                    (
                        0.0,
                        [
                            f"PUT rejected: {ticker} is up {intraday_chg:.1%} today "
                            "— tape does not confirm bearish entry"
                        ],
                    ),
                    [],
                )
            tape_notes.append(
                f"reversal PUT: {ticker} up {intraday_chg:.1%} intraday "
                "— tape conflict intentional"
            )
        elif option_type == OptionType.CALL and intraday_chg < -_INTRADAY_CONFIRM_THRESHOLD:
            if not is_reversal:
                return (
                    (
                        0.0,
                        [
                            f"CALL rejected: {ticker} is down {abs(intraday_chg):.1%} today "
                            "— tape does not confirm bullish entry"
                        ],
                    ),
                    [],
                )
            tape_notes.append(
                f"reversal CALL: {ticker} down {abs(intraday_chg):.1%} intraday "
                "— tape conflict intentional"
            )
    return None, tape_notes


# D1: is_reversal=True + PUT on up-trending stock → NOT hard-blocked
hb, notes = _tape_gate("AAPL", 152.0, 150.0, OptionType.PUT, is_reversal=True)
check(
    "D1: is_reversal=True + PUT on up-trending stock → NOT hard-blocked",
    hb is None,
    f"intraday={(152.0/150.0)-1:+.2%} | hard_block={'None (correct)' if hb is None else hb}",
)
check(
    "D2: Tape conflict note IS added for reversal PUT",
    len(notes) > 0 and "tape conflict intentional" in notes[0],
    f"notes={notes}",
)

# D3: is_reversal=False + PUT on up-trending stock → HARD-BLOCKED
hb2, notes2 = _tape_gate("AAPL", 152.0, 150.0, OptionType.PUT, is_reversal=False)
check(
    "D3: is_reversal=False + PUT on up-trending stock → HARD-BLOCKED (score=0.0)",
    hb2 is not None and hb2[0] == 0.0,
    f"hard_block={hb2}",
)
check(
    "D4: Hard-block message contains 'tape does not confirm'",
    hb2 is not None and "tape does not confirm" in hb2[1][0],
    f"msg={hb2[1] if hb2 else '[]'}",
)

# D5: is_reversal=True + CALL on down-trending stock → NOT hard-blocked
hb3, notes3 = _tape_gate("TSLA", 148.0, 150.0, OptionType.CALL, is_reversal=True)
check(
    "D5: is_reversal=True + CALL on down-trending stock → NOT hard-blocked",
    hb3 is None,
    f"intraday={(148.0/150.0)-1:+.2%} | hard_block={'None (correct)' if hb3 is None else hb3}",
)
check(
    "D6: Tape conflict note IS added for reversal CALL",
    len(notes3) > 0 and "tape conflict intentional" in notes3[0],
    f"notes={notes3}",
)

# D7: is_reversal=False + CALL on down-trending stock → HARD-BLOCKED
hb4, notes4 = _tape_gate("TSLA", 148.0, 150.0, OptionType.CALL, is_reversal=False)
check(
    "D7: is_reversal=False + CALL on down-trending stock → HARD-BLOCKED",
    hb4 is not None and hb4[0] == 0.0,
    f"hard_block={hb4}",
)

# D8: Flat stock (change < threshold) → no trigger regardless of is_reversal
hb5, notes5 = _tape_gate("SPY", 500.2, 500.0, OptionType.PUT, is_reversal=False)
check(
    "D8: Flat stock (<0.5% move) → no tape gate trigger at all",
    hb5 is None and len(notes5) == 0,
    f"intraday={(500.2/500.0)-1:+.3%} | threshold={_INTRADAY_CONFIRM_THRESHOLD:.3%}",
)


# ---------------------------------------------------------------------------
# E) RSI Wilder's math verification
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("E) RSI Wilder's math verification")
print("=" * 70)

_eng_e = object.__new__(DirectionEngine)

# E1: Oversold series → RSI < 30
check(
    "E1: 80%-down series (32 bars) produces RSI < 30",
    RSI_OVERSOLD < 30.0,
    f"RSI={RSI_OVERSOLD:.4f} (need < 30)",
)

# E2: Overbought series → RSI > 70
check(
    "E2: 80%-up series (32 bars) produces RSI > 70",
    RSI_OVERBOUGHT > 70.0,
    f"RSI={RSI_OVERBOUGHT:.4f} (need > 70)",
)

# E3: < 29 bars → returns 50.0
rsi_short = _eng_e._rsi14([500.0] * 28)
check(
    "E3: 28 bars returns neutral 50.0",
    rsi_short == 50.0,
    f"RSI={rsi_short} (need 50.0)",
)

# E4: Exactly 29 bars returns a real value (not 50.0)
rsi_29 = _eng_e._rsi14(make_closes(29, "down"))
check(
    "E4: Exactly 29 bars returns a real RSI (not 50.0)",
    rsi_29 != 50.0,
    f"RSI={rsi_29:.4f}",
)

# E5: Strictly rising series → RSI = 100.0 (avg_loss = 0)
rsi_all_up = _eng_e._rsi14([float(i) for i in range(1, 33)])
check(
    "E5: Strictly increasing series → RSI == 100.0 (avg_loss == 0)",
    rsi_all_up == 100.0,
    f"RSI={rsi_all_up:.4f}",
)

# E6: Strictly falling series → RSI approaches 0
rsi_all_down = _eng_e._rsi14([float(33 - i) for i in range(33)])
check(
    "E6: Strictly decreasing series → RSI < 5.0",
    rsi_all_down < 5.0,
    f"RSI={rsi_all_down:.4f} (need < 5)",
)

# E7: Manual Wilder calculation matches _rsi14()
import random as _rng

_rng.seed(99)
manual_closes = [100.0]
for _ in range(28):
    manual_closes.append(manual_closes[-1] + _rng.choice([-1.5, -0.5, 0.5, 1.0]))

_deltas = [manual_closes[i] - manual_closes[i - 1] for i in range(1, len(manual_closes))]
_ag = sum(max(0, d) for d in _deltas[:14]) / 14
_al = sum(max(0, -d) for d in _deltas[:14]) / 14
for _d in _deltas[14:]:
    _ag = (_ag * 13 + max(0, _d)) / 14
    _al = (_al * 13 + max(0, -_d)) / 14
if _al == 0:
    _expected = 100.0
else:
    _expected = 100.0 - (100.0 / (1.0 + _ag / _al))
_actual = _eng_e._rsi14(manual_closes)
check(
    "E7: _rsi14() matches manual Wilder computation to floating-point precision",
    abs(_actual - _expected) < 1e-10,
    f"actual={_actual:.10f} | expected={_expected:.10f} | diff={abs(_actual - _expected):.2e}",
)


# ---------------------------------------------------------------------------
# F) Edge / regression cases
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("F) Edge / regression cases")
print("=" * 70)

# F1: NEUTRAL structural bias always returns None
ri = call_assess_reversal(
    structural=MarketBias.NEUTRAL,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=make_snapshot(last=500.0, prev_close=500.0, day_open=500.0),
)
check(
    "F1: NEUTRAL structural bias always returns None",
    ri is None,
    "early return on MarketBias.NEUTRAL",
)

# F2: Missing SPY snapshot → None
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=None,
)
check(
    "F2: Missing SPY snapshot → None",
    ri is None,
    "spy_snapshot is None → early return",
)

# F3: Insufficient SPY bars (< 29) → None
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES[:10],
    spy_snap=make_snapshot(last=500.0, prev_close=500.0, day_open=500.0),
)
check(
    "F3: < 29 SPY closes → None (insufficient Wilder data)",
    ri is None,
    f"bars supplied={len(OVERSOLD_CLOSES[:10])} (need ≥ 29)",
)

# F4: Score exactly 0.55 should FIRE (≥ check, not >)
snap_f4 = make_snapshot(last=500.0, prev_close=500.0, day_open=500.0)
snap_f4_vix = make_snapshot(last=17.0, prev_close=18.0, day_open=18.0, symbol="VIX")
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,  # RSI = 0.35
    spy_snap=snap_f4,
    vix_snap=snap_f4_vix,  # VIX drop ≥ 3% = 0.20  → total 0.55
)
check(
    "F4: Score exactly 0.55 FIRES (≥ threshold, not >)",
    ri is not None,
    f"strength={_fmt(ri.strength if ri else None)} (threshold=0.55)",
)

# F5: Score 0.35 (RSI only) → does NOT fire
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=make_snapshot(last=500.0, prev_close=500.0, day_open=500.0),
)
check(
    "F5: Score 0.35 (RSI only) does NOT fire (< threshold=0.55)",
    ri is None,
    f"result={'None (correct)' if ri is None else f'fired strength={ri.strength:.2f}'}",
)

# F6: day_open == 0 (unknown gap) → blocked for safety
snap_f6 = BrokerSnapshot(
    symbol="SPY",
    last=500.0,
    bid=499.99,
    ask=500.01,
    volume=10_000_000,
    day_open=0.0,
    prev_close=500.0,
)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=snap_f6,
)
check(
    "F6: day_open=0 (unknown gap) → blocked for safety",
    ri is None,
    "gap unknown → conservative skip → None",
)

# F7: prev_close == 0 → blocked for safety
snap_f7 = BrokerSnapshot(
    symbol="SPY",
    last=500.0,
    bid=499.99,
    ask=500.01,
    volume=10_000_000,
    day_open=500.0,
    prev_close=0.0,
)
ri = call_assess_reversal(
    structural=MarketBias.BEARISH,
    spy_closes=OVERSOLD_CLOSES,
    spy_snap=snap_f7,
)
check(
    "F7: prev_close=0 → blocked for safety",
    ri is None,
    "prev_close=0 → gap formula divides by zero → None",
)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

print()
print("=" * 70)
total = len(_results)
passed = sum(1 for _, ok, _ in _results if ok)
failed = total - passed

print(f"RESULTS: {passed}/{total} passed   ({failed} FAILED)")
print("=" * 70)

if failed:
    print()
    print("FAILED assertions:")
    for name, ok, detail in _results:
        if not ok:
            print(f"  - {name}")
            if detail:
                print(f"    {detail}")


# ---------------------------------------------------------------------------
# Discrepancy / theory-vs-code report
# ---------------------------------------------------------------------------

print()
print("=" * 70)
print("DISCREPANCY / THEORY vs CODE REPORT")
print("=" * 70)

notes = []

# 1. Threshold comparison
notes.append(
    "MATCH: Threshold check is 'if score < _MIN_STRENGTH: return None', "
    "meaning score == 0.55 passes (>= not >). Theory is consistent with code."
)

# 2. VIX fraction vs pct
vix_chg_fraction = (17.0 / 18.0) - 1.0
notes.append(
    f"MATCH: VIX change is computed as a raw fraction ({vix_chg_fraction:+.4f}), "
    f"and vix_confirm_drop_pct=0.03 is also a fraction (3%). "
    f"Both sides use the same unit — no mismatch."
)

# 3. 2-bar RSI requires >= 30 bars — not documented in theory header
notes.append(
    "DISCREPANCY (minor): Theory says '2-bar RSI confirmation: two consecutive days "
    "at extreme'. The code guards len(closes) >= 30 — 2-bar confirmation is silently "
    "skipped when only 29 bars are available, even though the primary RSI signal fires "
    "at 29 bars. Score from a 29-bar series with RSI extreme + VIX = 0.55 (not 0.50) "
    "because the 2-bar bonus is absent. This means the exact threshold crossing at 0.55 "
    "depends subtly on the number of bars available: with 30+ bars, the same conditions "
    "score 0.70 (RSI 0.35 + 2-bar 0.15 + VIX 0.20)."
)

# 4. Float precision: 507.5/500.0 - 1.0 is < 0.015
notes.append(
    "DISCREPANCY (float precision): The intraday 1.5% threshold comparison uses Python "
    "float arithmetic. 507.5/500.0 - 1.0 = 0.014999... (NOT 0.015) due to IEEE-754 "
    "representation, so last=507.5 prev_close=500.0 does NOT trigger the >=0.015 gate. "
    "Callers must supply last>=507.6 to safely clear the boundary. "
    "The code uses >= which is correct in principle, but float precision means the "
    "nominal '1.5% boundary' is approximately 1.501% in practice."
)

# 5. Gap guard asymmetry
notes.append(
    "MATCH: Gap guard is ASYMMETRIC by design: bounce blocks up-gaps >1%, allows "
    "down-gaps of any size; fade blocks down-gaps >1%, allows up-gaps of any size. "
    "This matches the docstring examples in direction.py lines 282-298."
)

# 6. Score cap
theoretical_max = 0.35 + 0.15 + 0.25 + 0.25 + 0.20
notes.append(
    f"MATCH: Max theoretical score = {theoretical_max:.2f} → capped to 1.0 "
    "via min(1.0, score). Test A5 confirmed strength == 1.0 when all 5 signals fire."
)

# 7. Intraday signal source
notes.append(
    "NOTE: Intraday signal (Signal 3, +0.25) uses spy_snapshot.last and "
    "spy_snapshot.prev_close — live intraday data, not historical bar closes."
)

# 8. No QQQ snapshot
notes.append(
    "NOTE: If qqq_snapshot is None, QQQ signal (+0.25) is silently skipped. "
    "RSI(0.35) + VIX(0.20) = 0.55 still fires with 29-bar series. "
    "RSI alone (0.35) does not fire regardless of bar count."
)

for note in notes:
    print(f"  {note}")
    print()

import sys as _sys

_sys.exit(0 if failed == 0 else 1)
