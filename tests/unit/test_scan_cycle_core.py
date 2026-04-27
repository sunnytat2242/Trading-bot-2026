"""Unit tests for engine/scan_cycle.py core orchestration helpers.

Covers the functions identified in backlog item 3.0b:
- `_build_live_portfolio_state` — portfolio state construction + reversal flag
- `_iv_is_too_expensive` — IV/HV ratio gate helper
- `_passes_freshness_gate` — Minervini freshness overlay (pass/fail/direction block/ETF window)

All tests are pure-logic unit tests; no DB or broker connections required.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from core.models import Bar, OptionType, Timeframe
from engine.scan_cycle import (
    _build_live_portfolio_state,
    _iv_is_too_expensive,
    _passes_freshness_gate,
)
from risk.portfolio_risk import OpenPosition

UTC = UTC

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class _MockBrokerPosition:
    """Minimal broker position stub with attributes scan_cycle uses."""

    def __init__(self, symbol: str, qty: int = 1, asset_class: str = "us_equity") -> None:
        self.symbol = symbol
        self.qty = qty
        self.asset_class = asset_class


def _make_bar(
    close: float,
    *,
    low: float | None = None,
    high: float | None = None,
    volume: int = 500_000,
    ticker: str = "XOM",
) -> Bar:
    """Create a single daily Bar with sensible defaults."""
    return Bar(
        instrument_id=1,
        ticker=ticker,
        timeframe=Timeframe.D1,
        bar_time=datetime(2026, 1, 1, tzinfo=UTC),
        open=close,
        high=high if high is not None else close * 1.02,
        low=low if low is not None else close * 0.98,
        close=close,
        volume=volume,
    )


def _make_uniform_bars(n: int, close: float = 100.0, ticker: str = "XOM") -> list[Bar]:
    """Create n identical bars at the given close price."""
    return [_make_bar(close, ticker=ticker) for _ in range(n)]


def _bars_with_put_breakdown(
    n: int = 25,
    base_close: float = 100.0,
    breakdown_close: float = 90.0,
    breakdown_idx: int = -3,
    ticker: str = "XOM",
) -> list[Bar]:
    """n bars where one bar has close == low == breakdown_close.

    The breakdown bar is placed at `breakdown_idx` (Python negative index).
    Per the CLAUDE.md overlap note: close == low so that
    `close <= prior_low20` is satisfied when prior_low20 == breakdown_close.
    """
    bars = _make_uniform_bars(n, close=base_close, ticker=ticker)
    bars[breakdown_idx] = _make_bar(breakdown_close, low=breakdown_close, ticker=ticker)
    return bars


def _bars_with_call_breakout(
    n: int = 25,
    base_close: float = 100.0,
    breakout_close: float = 110.0,
    breakout_idx: int = -3,
    ticker: str = "XOM",
) -> list[Bar]:
    """n bars where one bar has close == high == breakout_close."""
    bars = _make_uniform_bars(n, close=base_close, ticker=ticker)
    bars[breakout_idx] = _make_bar(breakout_close, high=breakout_close, ticker=ticker)
    return bars


_NEUTRAL_SNAP = {"last": 99.0, "volume": 200_000}  # slightly down → neutral direction


# ===========================================================================
# _build_live_portfolio_state
# ===========================================================================


class TestBuildLivePortfolioState:
    def test_empty_broker_positions_returns_empty_state(self):
        held, open_pos, port_pos, sector_counts, beta = _build_live_portfolio_state([], {})
        assert held == set()
        assert open_pos == []
        assert port_pos == []
        assert sector_counts == {}
        assert beta == pytest.approx(0.0)

    def test_single_equity_position_creates_open_position(self):
        pos = _MockBrokerPosition("AAPL", qty=2, asset_class="us_equity")
        imap = {"AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.2}}
        held, open_pos, _, sector_counts, beta = _build_live_portfolio_state([pos], imap)

        assert held == {"AAPL"}
        assert len(open_pos) == 1
        p = open_pos[0]
        assert isinstance(p, OpenPosition)
        assert p.ticker == "AAPL"
        assert p.gics_sector == "Technology"
        assert p.beta == pytest.approx(1.2)
        assert p.contracts == 2
        assert p.is_reversal_trade is False

    def test_reversal_ticker_sets_is_reversal_trade_true(self):
        pos = _MockBrokerPosition("AAPL", qty=1, asset_class="us_equity")
        imap = {"AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.0}}
        _, open_pos, _, _, _ = _build_live_portfolio_state(
            [pos], imap, open_reversal_tickers={"AAPL"}
        )
        assert open_pos[0].is_reversal_trade is True

    def test_non_reversal_ticker_is_reversal_false_even_with_reversal_set(self):
        pos = _MockBrokerPosition("MSFT", qty=1, asset_class="us_equity")
        imap = {"MSFT": {"gics_sector": "Technology", "beta_to_spy": 0.9}}
        # open_reversal_tickers only contains AAPL — MSFT should be False
        _, open_pos, _, _, _ = _build_live_portfolio_state(
            [pos], imap, open_reversal_tickers={"AAPL"}
        )
        assert open_pos[0].is_reversal_trade is False

    def test_open_positions_and_portfolio_positions_are_same_object(self):
        pos = _MockBrokerPosition("AAPL", qty=1, asset_class="us_equity")
        imap = {"AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.0}}
        _, open_pos, port_pos, _, _ = _build_live_portfolio_state([pos], imap)
        assert open_pos is port_pos

    def test_multiple_contracts_from_same_ticker_aggregated(self):
        pos1 = _MockBrokerPosition("AAPL", qty=2, asset_class="us_equity")
        pos2 = _MockBrokerPosition("AAPL", qty=3, asset_class="us_equity")
        imap = {"AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.0}}
        held, open_pos, _, _, _ = _build_live_portfolio_state([pos1, pos2], imap)
        assert len(open_pos) == 1
        assert open_pos[0].contracts == 5
        assert held == {"AAPL"}

    def test_sector_counts_computed_correctly(self):
        pos1 = _MockBrokerPosition("AAPL", qty=1, asset_class="us_equity")
        pos2 = _MockBrokerPosition("MSFT", qty=1, asset_class="us_equity")
        pos3 = _MockBrokerPosition("JPM", qty=1, asset_class="us_equity")
        imap = {
            "AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.2},
            "MSFT": {"gics_sector": "Technology", "beta_to_spy": 0.9},
            "JPM": {"gics_sector": "Financials", "beta_to_spy": 1.1},
        }
        _, _, _, sector_counts, _ = _build_live_portfolio_state([pos1, pos2, pos3], imap)
        assert sector_counts["Technology"] == 2
        assert sector_counts["Financials"] == 1

    def test_portfolio_beta_is_sum_of_abs_betas_per_underlying(self):
        pos1 = _MockBrokerPosition("AAPL", qty=5, asset_class="us_equity")
        pos2 = _MockBrokerPosition("MSFT", qty=1, asset_class="us_equity")
        imap = {
            "AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.5},
            "MSFT": {"gics_sector": "Technology", "beta_to_spy": 0.8},
        }
        _, _, _, _, beta = _build_live_portfolio_state([pos1, pos2], imap)
        # Beta is per-underlying (not multiplied by contracts)
        assert beta == pytest.approx(1.5 + 0.8)

    def test_unknown_ticker_uses_sector_unknown_and_beta_one(self):
        pos = _MockBrokerPosition("UNKN", qty=1, asset_class="us_equity")
        _, open_pos, _, sector_counts, beta = _build_live_portfolio_state([pos], {})
        assert open_pos[0].gics_sector == "Unknown"
        assert open_pos[0].beta == pytest.approx(1.0)
        assert beta == pytest.approx(1.0)

    def test_option_position_underlying_ticker_extracted_from_occ_symbol(self):
        # OCC symbol "AAPL260327C00157000" → underlying ticker "AAPL"
        pos = _MockBrokerPosition("AAPL260327C00157000", qty=2, asset_class="option")
        imap = {"AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.2}}
        held, open_pos, _, _, _ = _build_live_portfolio_state([pos], imap)
        assert "AAPL" in held
        assert open_pos[0].ticker == "AAPL"
        assert open_pos[0].contracts == 2

    def test_multiple_different_tickers_all_in_held_set(self):
        pos1 = _MockBrokerPosition("AAPL", qty=1, asset_class="us_equity")
        pos2 = _MockBrokerPosition("JPM", qty=1, asset_class="us_equity")
        imap = {
            "AAPL": {"gics_sector": "Technology", "beta_to_spy": 1.2},
            "JPM": {"gics_sector": "Financials", "beta_to_spy": 1.1},
        }
        held, open_pos, _, _, _ = _build_live_portfolio_state([pos1, pos2], imap)
        assert held == {"AAPL", "JPM"}
        assert len(open_pos) == 2

    def test_no_reversal_tickers_arg_defaults_to_empty(self):
        pos = _MockBrokerPosition("XOM", qty=1, asset_class="us_equity")
        imap = {"XOM": {"gics_sector": "Energy", "beta_to_spy": 0.7}}
        _, open_pos, _, _, _ = _build_live_portfolio_state([pos], imap)
        assert open_pos[0].is_reversal_trade is False


# ===========================================================================
# _iv_is_too_expensive
# ===========================================================================


class TestIvIsToExpensive:
    def test_iv_above_threshold_returns_true(self):
        # 0.76 > 0.5 × 1.5 = 0.75 → blocked
        assert _iv_is_too_expensive(0.76, 0.5) is True

    def test_iv_at_threshold_returns_false(self):
        # 0.75 is NOT strictly greater than 0.75
        assert _iv_is_too_expensive(0.75, 0.5) is False

    def test_iv_below_threshold_returns_false(self):
        assert _iv_is_too_expensive(0.60, 0.5) is False

    def test_hv_zero_bypasses_check_regardless_of_iv(self):
        # When hv_20 == 0, gate is bypassed; never blocks even at extreme IV
        assert _iv_is_too_expensive(9.99, 0.0) is False
        assert _iv_is_too_expensive(100.0, 0.0) is False

    def test_boundary_just_above_threshold_blocked(self):
        # 0.7501 > 0.5 × 1.5 = 0.75
        assert _iv_is_too_expensive(0.7501, 0.5) is True

    def test_realistic_vix_spike_iv_blocked(self):
        # HV20=0.25 (25%), IV=0.45 (45%) → 0.45 > 0.25 × 1.5 = 0.375 → blocked
        assert _iv_is_too_expensive(0.45, 0.25) is True

    def test_reasonable_iv_not_blocked(self):
        # HV20=0.30, IV=0.40 → 0.40 < 0.30 × 1.5 = 0.45 → OK
        assert _iv_is_too_expensive(0.40, 0.30) is False


# ===========================================================================
# _passes_freshness_gate — PUT path
# ===========================================================================


class TestFreshnessGatePut:
    def test_put_passes_when_recent_close_below_prior_low20(self):
        """Standard pass: a breakdown bar exists within the 4-bar stock window."""
        bars = _bars_with_put_breakdown(
            n=25, base_close=100.0, breakdown_close=90.0, breakdown_idx=-3, ticker="XOM"
        )
        snap = {"last": 99.0, "volume": 200_000}
        passed, reason, meta = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is True
        assert "fresh PUT" in reason
        assert meta["bars_since_event"] == 2  # bar[-3] = 2 back from bar[-1]

    def test_put_blocked_when_no_recent_breakdown(self):
        """Fail: all recent closes are above the 20-day low."""
        bars = _make_uniform_bars(25, close=100.0, ticker="XOM")
        snap = {"last": 99.0, "volume": 200_000}
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is False
        assert "late_after_breakdown" in reason or "no close" in reason

    def test_put_blocked_when_stock_is_strongly_up_intraday(self):
        """Intraday direction guard: PUT rejected when stock is up >0.5%."""
        bars = _bars_with_put_breakdown(n=25, breakdown_idx=-3, ticker="XOM")
        # closes[-1] = 100.0; snap last = 101.1 → +1.1%
        snap = {"last": 101.1, "volume": 200_000}
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is False
        assert "up" in reason.lower() or "freshness" in reason.lower()

    def test_put_passes_when_stock_is_slightly_down_intraday(self):
        """Intraday direction neutral/down — does not block PUT."""
        bars = _bars_with_put_breakdown(n=25, breakdown_idx=-3, ticker="XOM")
        snap = {"last": 98.5, "volume": 200_000}
        passed, _, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is True

    def test_put_passes_when_stock_is_exactly_at_intraday_threshold(self):
        """Boundary: up exactly 0.5% does NOT block (uses strict >)."""
        bars = _bars_with_put_breakdown(n=25, breakdown_idx=-3, ticker="XOM")
        snap = {"last": 100.5, "volume": 200_000}  # exactly +0.5%
        passed, _, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is True


class TestFreshnessGatePutIndexEtf:
    def test_put_etf_uses_three_bar_window(self):
        """SPY/QQQ use max_bars=3; breakdown at bar[-4] is outside the window."""
        bars = _bars_with_put_breakdown(n=25, breakdown_idx=-4, ticker="SPY")
        snap = {"last": 99.0, "volume": 200_000}
        passed, reason, meta = _passes_freshness_gate("SPY", OptionType.PUT, bars, snap)
        # bar[-4] is 4 bars back — outside the 3-bar ETF window → should fail
        assert passed is False

    def test_put_etf_passes_when_breakdown_within_two_bars(self):
        """Breakdown at bar[-2] is within the 2-bar ETF window."""
        bars = _bars_with_put_breakdown(n=25, breakdown_idx=-2, ticker="SPY")
        # bar[-2] has close=low=90.0; bar[-1] has close=100.0
        # prior_high20 uses bars[-21:-1] which includes bar[-2]
        # bse = 1 (found at index 1 in reversed(closes))
        snap = {"last": 99.0, "volume": 200_000}
        passed, _, _ = _passes_freshness_gate("SPY", OptionType.PUT, bars, snap)
        assert passed is True


# ===========================================================================
# _passes_freshness_gate — CALL path
# ===========================================================================


class TestFreshnessGateCall:
    def test_call_passes_when_recent_close_above_prior_high20(self):
        """Standard pass: a breakout bar exists within the 4-bar stock window."""
        bars = _bars_with_call_breakout(
            n=25, base_close=100.0, breakout_close=110.0, breakout_idx=-3, ticker="XOM"
        )
        snap = {"last": 101.0, "volume": 200_000}
        passed, reason, meta = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        assert passed is True
        assert "fresh CALL" in reason
        assert meta["bars_since_event"] == 2

    def test_call_blocked_when_no_recent_breakout(self):
        """Fail: all recent closes are below the 20-day high."""
        bars = _make_uniform_bars(25, close=100.0, ticker="XOM")
        snap = {"last": 101.0, "volume": 200_000}
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        assert passed is False
        assert "stale CALL" in reason or "no close" in reason

    def test_call_blocked_when_stock_is_strongly_down_intraday(self):
        """Intraday direction guard: CALL rejected when stock is down >0.5%."""
        bars = _bars_with_call_breakout(n=25, breakout_idx=-3, ticker="XOM")
        snap = {"last": 98.9, "volume": 200_000}  # down ~1.1%
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        assert passed is False
        assert "down" in reason.lower() or "freshness" in reason.lower()

    def test_call_passes_when_stock_is_slightly_up_intraday(self):
        """Intraday direction neutral/up — does not block CALL."""
        bars = _bars_with_call_breakout(n=25, breakout_idx=-3, ticker="XOM")
        snap = {"last": 101.5, "volume": 200_000}
        passed, _, _ = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        assert passed is True

    def test_call_passes_when_just_inside_intraday_threshold(self):
        """Boundary: down 0.49% does NOT block (intraday_chg > -0.005 → strict < not triggered).

        Note: snap["last"]=99.5 evaluates to exactly -0.00500...004 due to IEEE 754
        rounding (99.5 / 100.0 - 1.0 < -0.005 in practice), so 99.51 is used
        to reliably stay above the -0.5% threshold.
        """
        bars = _bars_with_call_breakout(n=25, breakout_idx=-3, ticker="XOM")
        snap = {"last": 99.51, "volume": 200_000}  # -0.49% — inside threshold
        passed, _, _ = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        assert passed is True


class TestFreshnessGateCallIndexEtf:
    def test_call_etf_uses_three_bar_window(self):
        """SPY/QQQ use max_bars=3; breakout at bar[-4] is outside the window."""
        bars = _bars_with_call_breakout(n=25, breakout_idx=-4, ticker="SPY")
        snap = {"last": 101.0, "volume": 200_000}
        passed, reason, _ = _passes_freshness_gate("SPY", OptionType.CALL, bars, snap)
        assert passed is False

    def test_call_etf_passes_when_breakout_within_two_bars(self):
        """Breakout at bar[-2] is within the 2-bar ETF window."""
        bars = _bars_with_call_breakout(n=25, breakout_idx=-2, ticker="SPY")
        snap = {"last": 101.0, "volume": 200_000}
        passed, _, _ = _passes_freshness_gate("SPY", OptionType.CALL, bars, snap)
        assert passed is True


# ===========================================================================
# _passes_freshness_gate — edge cases
# ===========================================================================


class TestFreshnessGateEdgeCases:
    def test_insufficient_bars_returns_true_fail_open(self):
        """< 22 bars → gate is skipped (fail open) to avoid blocking valid trades."""
        bars = _make_uniform_bars(10, ticker="XOM")
        snap = {"last": 99.0, "volume": 100_000}
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        assert passed is True
        assert "insufficient" in reason.lower()

    def test_exactly_22_bars_does_not_skip_gate(self):
        """22 bars is the minimum — gate is enforced, not skipped."""
        bars = _make_uniform_bars(22, ticker="XOM")
        snap = {"last": 99.0, "volume": 100_000}
        passed, reason, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        # No breakdown → gate should block (not skip)
        assert "insufficient" not in reason.lower()

    def test_put_meta_contains_required_keys(self):
        """Meta dict always includes core diagnostic fields."""
        bars = _bars_with_put_breakdown(n=25, ticker="XOM")
        snap = {"last": 99.0, "volume": 200_000}
        _, _, meta = _passes_freshness_gate("XOM", OptionType.PUT, bars, snap)
        for key in (
            "prior_level",
            "bars_since_event",
            "intraday_chg",
            "volume_ratio",
            "break_distance_pct",
            "is_index_etf",
        ):
            assert key in meta, f"Missing meta key: {key}"

    def test_call_meta_contains_required_keys(self):
        """Meta dict always includes core diagnostic fields for CALLs."""
        bars = _bars_with_call_breakout(n=25, ticker="XOM")
        snap = {"last": 101.0, "volume": 200_000}
        _, _, meta = _passes_freshness_gate("XOM", OptionType.CALL, bars, snap)
        for key in ("prior_level", "bars_since_event", "intraday_chg", "is_index_etf"):
            assert key in meta, f"Missing meta key: {key}"

    def test_stock_and_etf_same_bars_different_outcome(self):
        """Same bar set gives different result for stock vs index ETF due to window size.

        Breakdown at bar[-4]: passes for stock (4-bar window) but fails for ETF (3-bar window).
        """
        bars_xom = _bars_with_put_breakdown(n=25, breakdown_idx=-4, ticker="XOM")
        bars_spy = _bars_with_put_breakdown(n=25, breakdown_idx=-4, ticker="SPY")
        snap = {"last": 99.0, "volume": 200_000}

        passed_stock, _, _ = _passes_freshness_gate("XOM", OptionType.PUT, bars_xom, snap)
        passed_etf, _, _ = _passes_freshness_gate("SPY", OptionType.PUT, bars_spy, snap)

        assert passed_stock is True
        assert passed_etf is False
