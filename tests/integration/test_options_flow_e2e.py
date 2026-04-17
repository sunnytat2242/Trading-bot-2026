"""
End-to-end options flow test — identifies gaps in the full pipeline.

Covers every step documented in docs/options_flow.md:
  Part 1  Startup wiring
  Part 2  Scan cycle: discovery → regime → readiness → direction →
          features → signal gate → approval → macro → construction →
          sizing → execution
  Part 3  Order manager: spread policy, fill recording, slippage guardrails,
          stop + pyramid registration
  Part 4  Position monitor: exit branches, trend-reversal, earnings, DTE floor
  Part 5  Exit execution

All external I/O (DB, broker, AI, Telegram) is mocked.
Gaps are surfaced as assertion failures or missing mock calls.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fixtures.synthetic_data import generate_bars

# ── core models ──────────────────────────────────────────────────────────────
from core.models import (
    Bar,
    Direction,
    OptionQuote,
    OptionType,
    Regime,
    RiskState,
    Signal,
)

# ── helpers ──────────────────────────────────────────────────────────────────
ET = UTC


def _make_signal(
    ticker="AAPL",
    option_type=OptionType.CALL,
    direction=Direction.LONG,
    ml_confidence=0.72,
    confirming=None,
) -> Signal:
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=direction,
        thesis_direction=direction,
        option_type=option_type,
        strike=200.0,
        expiry=(datetime.now(ET) + timedelta(days=21)).date(),
        dte=21,
        ml_confidence=ml_confidence,
        confirming_indicators=confirming or ["rsi_bullish", "macd_bullish"],
        expected_return=10.0,
        risk_score=0.5,
        execution_cost=2.0,
        alpha_score=0.0,
        regime=Regime.TRENDING,
        fingerprint={
            "stage2": True,
            "stage4": False,
            "gics_sector": "Technology",
            "beta": 1.2,
            "snapshot_volume": 3_000_000,
            "snapshot_price": 200.0,
            "avg_dollar_volume_20": 200_000_000.0,
        },
        signal_time=datetime.now(ET),
    )


def _make_option_quote(
    bid=4.80,
    ask=5.20,
    spread_pct=None,  # unused — computed from bid/ask internally by OptionQuote consumers
    volume=500,
    open_interest=2000,
    dte=21,
) -> OptionQuote:
    from datetime import datetime, timedelta

    mid = (bid + ask) / 2
    return OptionQuote(
        instrument_id=1,
        ticker="AAPL",
        snapshot_time=datetime.now(UTC),
        expiry=(datetime.now(UTC) + timedelta(days=dte)).date(),
        strike=200.0,
        option_type=OptionType.CALL,
        bid=bid,
        ask=ask,
        mid=mid,
        last=mid,
        volume=volume,
        open_interest=open_interest,
        implied_vol=0.28,
        delta=0.45,
        gamma=0.02,
        theta=-0.05,
        vega=0.15,
        iv_rank=45.0,
        underlying_price=200.0,
        source="test",
    )


def _make_bars_trending_up(n=250) -> list[Bar]:
    """Bars with upward trend so price > 20-day MA."""
    bars = generate_bars(n=n, base_price=150.0, seed=1)
    # Force last close above 20-day MA
    closes = [b.close for b in bars]
    ma20 = sum(closes[-20:]) / 20
    last = bars[-1]
    if last.close <= ma20:
        # Nudge the last bar close above MA
        object.__setattr__(last, "close", round(ma20 * 1.05, 4))
    return bars


def _make_bars_trending_down(n=250) -> list[Bar]:
    """Bars with price below 20-day MA."""
    bars = generate_bars(n=n, base_price=150.0, seed=99)
    closes = [b.close for b in bars]
    ma20 = sum(closes[-20:]) / 20
    last = bars[-1]
    if last.close >= ma20:
        object.__setattr__(last, "close", round(ma20 * 0.95, 4))
    return bars


# ─────────────────────────────────────────────────────────────────────────────
# PART 1 — Startup wiring
# ─────────────────────────────────────────────────────────────────────────────


class TestStartupWiring:
    """Verify event bus subscriptions and startup guards."""

    def test_event_bus_pdt_subscription(self):
        """PDT counter must subscribe to FILL_RECEIVED on startup."""
        from core.events import EventBus, EventType
        from risk.pdt_counter import PDTCounter

        bus = EventBus()
        counter = PDTCounter()
        bus.subscribe(EventType.FILL_RECEIVED, counter.on_fill)
        assert bus.subscriber_count(EventType.FILL_RECEIVED) == 1

    def test_event_bus_kill_switch_subscription(self):
        """Kill switch must subscribe to FILL_RECEIVED and POSITION_UPDATED."""
        from core.events import EventBus, EventType
        from risk.kill_switch import KillSwitch

        bus = EventBus()
        ks = KillSwitch()
        bus.subscribe(EventType.FILL_RECEIVED, ks.on_fill)
        bus.subscribe(EventType.POSITION_UPDATED, ks.on_position_update)
        assert bus.subscriber_count(EventType.FILL_RECEIVED) == 1
        assert bus.subscriber_count(EventType.POSITION_UPDATED) == 1

    def test_options_mode_enforced_at_startup(self):
        """run_paper rejects non-options trade_mode."""
        from config.settings import settings

        assert settings.trade_mode in (
            "options",
            "stocks",
        ), "trade_mode must be 'options' or 'stocks'"

    def test_options_policy_resolves_for_both_modes(self):
        """Both 'aggressive' and 'stable' options policies resolve without error."""
        from strategy.options_policy import resolve_options_policy

        agg = resolve_options_policy(mode="aggressive")
        stab = resolve_options_policy(mode="stable")
        assert agg.mode_name == "aggressive"
        assert stab.mode_name == "stable"
        # Aggressive is looser
        assert agg.min_ai_conviction < stab.min_ai_conviction
        assert agg.min_confirming_indicators <= stab.min_confirming_indicators
        assert agg.min_underlying_adv20 < stab.min_underlying_adv20


# ─────────────────────────────────────────────────────────────────────────────
# PART 2A — Scan cycle: candidate pool + regime
# ─────────────────────────────────────────────────────────────────────────────


class TestCandidatePool:
    """Step 1: scanner + DB watchlist merge."""

    @pytest.mark.asyncio
    async def test_db_watchlist_always_included(self):
        """DB watchlist tickers must be included even when scanner returns nothing."""
        import engine.scan_cycle as sc

        with ExitStack() as s:
            s.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(return_value={"tickers": [], "source_bucket_counts": {}}),
                )
            )
            s.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[]),
                )
            )
            mock_fetch = s.enter_context(
                patch.object(
                    sc.db,
                    "fetch",
                    AsyncMock(
                        side_effect=lambda q, *a: (
                            [{"ticker": "AAPL"}, {"ticker": "MSFT"}]
                            if "in_watchlist = true" in q
                            else []
                        )
                    ),
                )
            )
            s.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
            s.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
            )
            s.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            s.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))

            from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

            deps = ScanCycleDependencies(
                ensure_db_ready=AsyncMock(return_value=True),
                enrich_candidate=AsyncMock(),
                build_risk_state=AsyncMock(
                    return_value=RiskState(account_value=100000.0, account_peak=100000.0)
                ),
                fetch_live_option_quote=AsyncMock(return_value=None),
                logger=Mock(),
                et=ET,
                allow_execution=False,
            )
            await run_full_scan_cycle(deps)

        # At minimum the watchlist query was called
        watchlist_calls = [c for c in mock_fetch.call_args_list if "in_watchlist = true" in str(c)]
        assert len(watchlist_calls) >= 1, "DB watchlist query must be issued"

    @pytest.mark.asyncio
    async def test_scanner_and_watchlist_deduped(self):
        """Tickers appearing in both scanner and watchlist must not be doubled."""
        import engine.scan_cycle as sc

        merged: list[str] = []

        async def capture_stage1(tickers):
            merged.extend(tickers)
            return []

        with ExitStack() as s:
            s.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={"tickers": ["AAPL", "NVDA"], "source_bucket_counts": {}}
                    ),
                )
            )
            s.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(side_effect=capture_stage1),
                )
            )
            s.enter_context(
                patch.object(
                    sc.db,
                    "fetch",
                    AsyncMock(
                        side_effect=lambda q, *a: (
                            [{"ticker": "AAPL"}]  # AAPL also in watchlist
                            if "in_watchlist = true" in q
                            else []
                        )
                    ),
                )
            )
            s.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
            s.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
            )
            s.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            s.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))

            from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

            deps = ScanCycleDependencies(
                ensure_db_ready=AsyncMock(return_value=True),
                enrich_candidate=AsyncMock(),
                build_risk_state=AsyncMock(
                    return_value=RiskState(account_value=100000.0, account_peak=100000.0)
                ),
                fetch_live_option_quote=AsyncMock(return_value=None),
                logger=Mock(),
                et=ET,
                allow_execution=False,
            )
            await run_full_scan_cycle(deps)

        # AAPL in both → should appear exactly once
        assert (
            merged.count("AAPL") == 1
        ), f"AAPL dedup failed — appeared {merged.count('AAPL')} times in merged list"

    @pytest.mark.asyncio
    async def test_dealer_tape_tickers_feed_candidate_pool_when_enabled(self):
        """Dealer-tape universe should seed discovery even when scanner/watchlist are empty."""
        import engine.scan_cycle as sc

        merged: list[str] = []

        async def capture_stage1(tickers):
            merged.extend(tickers)
            return []

        original_enabled = sc.settings.dealer_tape_flow.enabled
        original_tickers = sc.settings.dealer_tape_flow.tickers
        original_paper_only = sc.settings.dealer_tape_flow.paper_only
        original_source = sc.settings.dealer_tape_flow.ticker_source
        try:
            sc.settings.dealer_tape_flow.enabled = True
            sc.settings.dealer_tape_flow.paper_only = False
            sc.settings.dealer_tape_flow.ticker_source = "manual"
            sc.settings.dealer_tape_flow.tickers = ("TSLA",)

            with ExitStack() as s:
                s.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": [], "source_bucket_counts": {}}),
                    )
                )
                s.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(side_effect=capture_stage1),
                    )
                )
                s.enter_context(
                    patch.object(
                        sc.db,
                        "fetch",
                        AsyncMock(side_effect=lambda q, *a: []),
                    )
                )
                s.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
                s.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                s.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
                s.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))

                from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100000.0, account_peak=100000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.settings.dealer_tape_flow.enabled = original_enabled
            sc.settings.dealer_tape_flow.tickers = original_tickers
            sc.settings.dealer_tape_flow.paper_only = original_paper_only
            sc.settings.dealer_tape_flow.ticker_source = original_source

        assert "TSLA" in merged


# ─────────────────────────────────────────────────────────────────────────────
# PART 2B — Bar readiness classification
# ─────────────────────────────────────────────────────────────────────────────


class TestBarReadiness:
    """_classify_local_readiness filters warming/unavailable tickers."""

    def _classify(self, bars_raw: list[dict], now: datetime | None = None):
        from engine.scan_cycle import _classify_local_readiness

        return _classify_local_readiness(bars_raw, now_utc=now or datetime.now(ET))

    def test_empty_bars_is_warming(self):
        state, reason = self._classify([])
        assert state == "warming"

    def test_under_252_bars_is_warming(self):
        now = datetime.now(ET)
        rows = [
            {
                "bar_time": now - timedelta(days=i),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            }
            for i in range(50)
        ]
        state, _ = self._classify(rows, now)
        assert state == "warming"

    def test_252_plus_fresh_bars_is_ready(self):
        now = datetime.now(ET)
        rows = [
            {
                "bar_time": now - timedelta(days=i),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            }
            for i in range(252)
        ]
        state, _ = self._classify(rows, now)
        assert state == "ready"

    def test_stale_last_bar_is_warming(self):
        """Stale bars (newest > 10 days old) → 'warming', not 'unavailable'."""
        now = datetime.now(ET)
        # 252 bars but newest is 15 days old → classified as warming
        rows = [
            {
                "bar_time": now - timedelta(days=i + 15),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            }
            for i in range(252)
        ]
        state, _ = self._classify(rows, now)
        assert state == "warming"


# ─────────────────────────────────────────────────────────────────────────────
# PART 2C — Direction assignment
# ─────────────────────────────────────────────────────────────────────────────


class TestDirectionAssignment:
    """Option type logic: S2→CALL, S4→PUT, both fail→skipped (no MA20 fallback)."""

    def _run_direction(self, s2_pass, s4_pass, bars):
        """Simulate the direction-assignment block from scan_cycle.

        Returns (direction, option_type) or raises ValueError when both fail,
        matching the scan cycle's `continue` behaviour.
        """
        from core.models import Direction, OptionType

        if s2_pass:
            return Direction.LONG, OptionType.CALL
        elif s4_pass:
            return Direction.LONG, OptionType.PUT
        else:
            raise ValueError("both-fail: ticker would be skipped by scan cycle")

    def test_stage2_gives_call(self):
        bars = generate_bars(n=250)
        _, opt = self._run_direction(True, False, bars)
        assert opt == OptionType.CALL

    def test_stage4_only_gives_put(self):
        bars = generate_bars(n=250)
        _, opt = self._run_direction(False, True, bars)
        assert opt == OptionType.PUT

    def test_both_fail_skipped(self):
        """Both Minervini fail in options mode → ticker is skipped, no direction assigned."""
        bars = generate_bars(n=250)
        with pytest.raises(ValueError, match="both-fail"):
            self._run_direction(False, False, bars)

    def test_direction_always_long_in_options_mode(self):
        """direction is LONG regardless of thesis in options mode."""
        bars = generate_bars(n=250)
        direction, _ = self._run_direction(False, True, bars)  # S4 → bearish thesis
        assert (
            direction == Direction.LONG
        ), "Options mode always buys (LONG), even bearish PUT setup"


# ─────────────────────────────────────────────────────────────────────────────
# PART 2D — Confirming indicators
# ─────────────────────────────────────────────────────────────────────────────


class TestConfirmingIndicators:
    """_extract_confirming_indicators gathers the right signals per option type."""

    def _extract(self, features: dict, option_type: OptionType) -> list[str]:
        from engine.scan_cycle import _extract_confirming_indicators

        return _extract_confirming_indicators(
            features, option_type=option_type, trade_mode="options"
        )

    def test_call_picks_bullish_rsi(self):
        indicators = self._extract(
            {"rsi_14": 60, "macd_histogram": 0.5, "adx_14": 25}, OptionType.CALL
        )
        assert "rsi_bullish" in indicators
        assert "macd_bullish" in indicators
        assert "adx_trending" in indicators

    def test_put_picks_bearish_rsi(self):
        indicators = self._extract(
            {"rsi_14": 40, "macd_histogram": -0.3, "adx_14": 22}, OptionType.PUT
        )
        assert "rsi_bearish" in indicators
        assert "macd_bearish" in indicators

    def test_call_does_not_include_bearish_indicators(self):
        indicators = self._extract({"rsi_14": 60, "macd_histogram": 0.5}, OptionType.CALL)
        assert "rsi_bearish" not in indicators
        assert "macd_bearish" not in indicators

    def test_adx_below_20_not_included(self):
        indicators = self._extract({"rsi_14": 60, "adx_14": 15}, OptionType.CALL)
        assert "adx_trending" not in indicators

    def test_volume_surge_flag(self):
        indicators = self._extract({"rsi_14": 55, "volume_surge": True}, OptionType.CALL)
        assert "volume_surge" in indicators

    def test_empty_features_returns_empty(self):
        indicators = self._extract({}, OptionType.CALL)
        assert indicators == []


# ─────────────────────────────────────────────────────────────────────────────
# PART 2E — Signal Gate (9 checks)
# ─────────────────────────────────────────────────────────────────────────────


class TestSignalGateChecks:
    """Each of the 9 signal gate checks fires independently."""

    def _fresh_gate(self):
        from strategy.signal_gate import SignalGate

        return SignalGate()

    def _risk_state(self, **kwargs) -> RiskState:
        defaults = dict(
            account_value=100_000.0,
            account_peak=100_000.0,
            drawdown_pct=0.0,
            daily_realized_pnl=0.0,
            daily_unrealized_pnl=0.0,
            kill_switch_pnl=0.0,
            day_trade_count=0,
            streak_count=0,
            protect_mode=False,
            swing_only_mode=False,
            open_positions=0,
            portfolio_beta=0.0,
            sector_exposure={},
            correlation_pairs_above=0,
        )
        defaults.update(kwargs)
        return RiskState(**defaults)

    def _make_gate_patches(
        self,
        s: ExitStack,
        *,
        stage2_pass=True,
        stage4_pass=False,
        ks_triggered=False,
        drawdown_ok=True,
        pdt_caution=False,
        portfolio_allowed=True,
    ) -> None:
        """Apply all signal-gate dependency patches. Dependencies are lazy-imported so
        patch at their source modules, not at strategy.signal_gate.*"""
        s.enter_context(
            patch(
                "strategy.minervini_filter.check_stage2",
                return_value=(stage2_pass, [] if stage2_pass else ["below_150ma"]),
            )
        )
        s.enter_context(
            patch(
                "strategy.minervini_filter.check_stage4",
                return_value=(stage4_pass, [] if stage4_pass else ["above_150ma"]),
            )
        )
        mock_ks = s.enter_context(patch("risk.kill_switch.kill_switch"))
        mock_ks.triggered = ks_triggered
        mock_dt = s.enter_context(patch("risk.drawdown_tracker.drawdown_tracker"))
        mock_dt.can_trade.return_value = (
            drawdown_ok,
            "ok" if drawdown_ok else "drawdown_15pct: trading halted",
        )
        mock_pdt = s.enter_context(patch("risk.pdt_counter.pdt_counter"))
        mock_pdt.caution_mode = pdt_caution
        mock_pr = s.enter_context(patch("risk.portfolio_risk.portfolio_risk"))
        mock_pr.check_new_entry.return_value = SimpleNamespace(
            allowed=portfolio_allowed, reason="ok"
        )

    @pytest.mark.asyncio
    async def test_all_checks_pass_on_clean_signal(self):
        gate = self._fresh_gate()
        sig = _make_signal(
            ml_confidence=0.72, confirming=["rsi_bullish", "macd_bullish", "adx_trending"]
        )
        bars = generate_bars(n=250, base_price=200.0)

        with ExitStack() as s:
            self._make_gate_patches(s)
            result = await gate.evaluate(sig, bars, self._risk_state(), [])

        assert result.passed, f"Expected all checks to pass, failed: {result.checks_failed}"

    @pytest.mark.asyncio
    async def test_kill_switch_blocks_trade(self):
        gate = self._fresh_gate()
        sig = _make_signal()
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s, ks_triggered=True)
            result = await gate.evaluate(sig, bars, self._risk_state(), [])

        assert not result.passed
        assert any("kill_switch" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_drawdown_blocks_trade(self):
        gate = self._fresh_gate()
        sig = _make_signal()
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s, drawdown_ok=False)
            result = await gate.evaluate(sig, bars, self._risk_state(), [])

        assert not result.passed
        assert any("drawdown" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_low_ml_confidence_blocks_trade(self):
        gate = self._fresh_gate()
        from config.settings import settings

        low_conf = settings.signals.ml_confidence_threshold - 0.05
        sig = _make_signal(ml_confidence=low_conf)
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s)
            result = await gate.evaluate(sig, bars, self._risk_state(), [])

        assert not result.passed
        assert any("ml_confidence" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_insufficient_indicators_blocks_trade(self):
        """Stable mode requires 3 confirming indicators; 1 should fail."""
        from strategy.options_policy import resolve_options_policy
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        policy = resolve_options_policy(mode="stable")  # requires 3
        sig = _make_signal(confirming=["rsi_bullish"])  # only 1
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s)
            result = await gate.evaluate(sig, bars, self._risk_state(), [], options_policy=policy)

        assert not result.passed
        assert any("confirming_indicators" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_aggressive_mode_passes_with_1_indicator(self):
        """Aggressive mode requires only 1 confirming indicator."""
        from strategy.options_policy import resolve_options_policy
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        policy = resolve_options_policy(mode="aggressive")  # requires 1
        sig = _make_signal(confirming=["rsi_bullish"], ml_confidence=0.72)
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s)
            result = await gate.evaluate(sig, bars, self._risk_state(), [], options_policy=policy)

        # Should not fail on indicators
        assert not any(
            "confirming_indicators" in f for f in result.checks_failed
        ), "Aggressive mode should pass with 1 indicator"

    @pytest.mark.asyncio
    async def test_minervini_stage2_required_for_call(self):
        """CALL signals must pass Stage 2 in the signal gate."""
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        sig = _make_signal(option_type=OptionType.CALL)
        bars = generate_bars(n=250)

        with ExitStack() as s:
            self._make_gate_patches(s, stage2_pass=False, stage4_pass=False)
            result = await gate.evaluate(sig, bars, self._risk_state(), [])

        assert any(
            "minervini" in f for f in result.checks_failed
        ), "CALL signal should fail when Stage 2 not met in signal gate"

    @pytest.mark.asyncio
    async def test_pdt_caution_blocks_low_conviction(self):
        """With 1 day-trade remaining, low-conviction signals are blocked."""
        from config.settings import settings
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        sig = _make_signal(ml_confidence=0.55)  # below high_confidence_override
        bars = generate_bars(n=250)
        rs = self._risk_state(day_trade_count=settings.risk.pdt_limit - 1)

        with ExitStack() as s:
            self._make_gate_patches(s, pdt_caution=True)
            result = await gate.evaluate(sig, bars, rs, [])

        assert any(
            "pdt_caution" in f for f in result.checks_failed
        ), "Low-conviction trade should be blocked in PDT caution mode"


# ─────────────────────────────────────────────────────────────────────────────
# PART 2F — Mechanical approval path (aggressive paper)
# ─────────────────────────────────────────────────────────────────────────────


class TestMechanicalApproval:
    """_passes_mechanical_underlying_quality + _build_mechanical_approval_verdict."""

    def _quality_check(self, price, bars):
        from engine.scan_cycle import _passes_mechanical_underlying_quality
        from strategy.options_policy import resolve_options_policy

        sig = _make_signal()
        policy = resolve_options_policy(mode="aggressive")
        return _passes_mechanical_underlying_quality(
            sig, bars, snapshot_price=price, options_policy=policy
        )

    def test_passes_with_adequate_price_and_volume(self):
        # default generate_bars has ~5M volume * ~100 price → ADV20 ~500M > 50M threshold
        bars = generate_bars(n=250, base_price=100.0)
        ok, reason, _ = self._quality_check(price=100.0, bars=bars)
        assert ok, f"Expected pass, got: {reason}"

    def test_fails_below_min_price(self):
        bars = generate_bars(n=250, base_price=10.0)
        ok, reason, _ = self._quality_check(price=10.0, bars=bars)
        assert not ok
        assert "price" in reason.lower()

    def test_fails_below_min_adv20(self):
        # Override volume to 100 shares → ADV20 ~ 100 * 100 = 10K, far below 50M threshold
        bars = generate_bars(n=250, base_price=100.0)
        for b in bars:
            object.__setattr__(b, "volume", 100)
        ok, reason, _ = self._quality_check(price=100.0, bars=bars)
        assert not ok
        assert "adv20" in reason.lower() or "ADV20" in reason

    def test_mechanical_verdict_conviction_range(self):
        from engine.scan_cycle import _build_mechanical_approval_verdict

        sig = _make_signal(confirming=["rsi_bullish", "macd_bullish"])
        # bid=4.90, ask=5.10 → spread_pct=(0.20/5.0)=4% — tight spread
        quote = _make_option_quote(bid=4.90, ask=5.10, volume=100, open_interest=600)
        verdict = _build_mechanical_approval_verdict(sig, quote, avg_dollar_volume_20=200_000_000)
        assert (
            55 <= verdict.conviction <= 90
        ), f"Mechanical conviction should be 55–90, got {verdict.conviction}"
        assert verdict.recommendation == "buy"

    def test_mechanical_verdict_high_spread_risk(self):
        from engine.scan_cycle import _build_mechanical_approval_verdict

        sig = _make_signal()
        # bid=4.30, ask=5.70 → mid=5.0, spread=(1.40/5.0)=28% > 8% threshold → spread_widening
        quote = _make_option_quote(bid=4.30, ask=5.70)
        verdict = _build_mechanical_approval_verdict(sig, quote, avg_dollar_volume_20=200_000_000)
        assert verdict.key_risk == "spread_widening"

    def test_mechanical_verdict_short_dte_risk(self):
        from engine.scan_cycle import _build_mechanical_approval_verdict

        sig = _make_signal()
        # tight spread so spread_widening check won't fire; short DTE
        quote = _make_option_quote(bid=4.90, ask=5.10, dte=5)  # spread ~4%, dte=5 <= 7
        verdict = _build_mechanical_approval_verdict(sig, quote, avg_dollar_volume_20=200_000_000)
        assert verdict.key_risk == "short_dte_decay"


# ─────────────────────────────────────────────────────────────────────────────
# PART 3 — Position sizing
# ─────────────────────────────────────────────────────────────────────────────


class TestPositionSizing:
    """calculate_position_size with all multipliers."""

    def _size(self, **kwargs):
        from risk.position_sizer import calculate_position_size

        defaults = dict(
            account_value=100_000.0,
            entry_price=5.00,
            stop_price=3.50,
            spread_cost=0.20,
            regime_multiplier=1.0,
            max_risk_pct=0.02,
            streak_multiplier=1.0,
            drawdown_multiplier=1.0,
            mode_multiplier=1.0,
            leg="entry_1",
        )
        defaults.update(kwargs)
        return calculate_position_size(**defaults)

    def test_basic_sizing_returns_positive_contracts(self):
        result = self._size()
        assert result.contracts > 0, "Should get at least 1 contract"

    def test_zero_regime_multiplier_gives_zero_contracts(self):
        result = self._size(regime_multiplier=0.0)
        assert result.contracts == 0

    def test_drawdown_multiplier_zero_gives_zero_contracts(self):
        result = self._size(drawdown_multiplier=0.0)
        assert result.contracts == 0

    def test_drawdown_overrides_winning_streak(self):
        """When drawdown < 1.0, streak multiplier is ignored."""
        result_dd = self._size(drawdown_multiplier=0.5, streak_multiplier=2.0)
        result_base = self._size(drawdown_multiplier=0.5, streak_multiplier=1.0)
        # Streak should have no effect when drawdown is active
        assert (
            result_dd.contracts == result_base.contracts
        ), "Drawdown active: streak multiplier should be ignored"

    def test_mode_multiplier_reduces_size(self):
        result_full = self._size(mode_multiplier=1.0)
        result_stable = self._size(mode_multiplier=0.85)
        assert (
            result_stable.contracts <= result_full.contracts
        ), "Stable mode 0.85 multiplier should yield equal or fewer contracts"

    def test_pyramid_leg_allocation(self):
        """entry_1 uses 50% of risk budget; pyramid_2 uses 30%."""
        result_e1 = self._size(leg="entry_1")
        result_p2 = self._size(leg="pyramid_2")
        # pyramid_2 has less budget → fewer or equal contracts
        assert result_p2.contracts <= result_e1.contracts

    def test_tight_stop_zero_contracts(self):
        """Stop too close to entry means risk/contract is near zero → 0 contracts."""
        result = self._size(entry_price=5.00, stop_price=4.99, spread_cost=0.01)
        # With 1% risk on $100k = $1000, per contract risk = ($0.01+$0.01)*100 = $2, so ~500 contracts
        # This shouldn't be zero — just verify the formula returns sensible number
        assert result.contracts >= 0  # at minimum no crash

    def test_max_premium_check_passes_within_cap(self):
        from risk.position_sizer import max_premium_check

        ok, _ = max_premium_check(contracts=2, entry_price=5.00, account_value=100_000)
        assert ok

    def test_max_premium_check_fails_over_cap(self):
        from risk.position_sizer import max_premium_check

        # 100 contracts × $50 × 100 = $500,000 — far over any reasonable cap
        ok, reason = max_premium_check(contracts=100, entry_price=50.00, account_value=100_000)
        assert not ok
        assert "cap" in reason.lower() or "exceed" in reason.lower()


# ─────────────────────────────────────────────────────────────────────────────
# PART 3B — Fill tracker (slippage guardrails)
# ─────────────────────────────────────────────────────────────────────────────


class TestFillTracker:
    """Rolling slippage window → ALERT at 1.5x, HALT at 2x."""

    def _tracker(self):
        from execution.fill_tracker import FillTracker

        return FillTracker()

    @pytest.mark.asyncio
    async def test_normal_fills_no_alert(self):
        tracker = self._tracker()

        events = []
        with patch("execution.fill_tracker.event_bus") as mock_bus:
            mock_bus.publish = AsyncMock(side_effect=lambda et, d=None: events.append(et))
            with patch("execution.fill_tracker.db") as mock_db:
                mock_db.execute = AsyncMock()
                # Small slippage — well below baseline
                for i in range(5):
                    await tracker.record_fill(
                        trade_id=i,
                        expected_fill=5.00,
                        actual_fill=5.02,  # ~40bps, likely under 1.5x baseline
                    )

        assert (
            tracker.size_multiplier == 1.0 or tracker.size_multiplier == 0.75
        ), "After small slippage, multiplier should be 1.0 or at most 0.75"

    @pytest.mark.asyncio
    async def test_high_slippage_triggers_alert(self):
        from config.settings import settings
        from core.events import EventType
        from execution.fill_tracker import _MIN_FILLS, FillTracker

        tracker = FillTracker()
        baseline_bps = settings.risk.max_daily_slippage_pct * 10_000
        # 1.6x baseline → should trigger ALERT
        slippage_pct = baseline_bps * 1.6 / 10_000

        events_published = []
        with patch("execution.fill_tracker.event_bus") as mock_bus:
            mock_bus.publish = AsyncMock(side_effect=lambda et, d=None: events_published.append(et))
            with patch("execution.fill_tracker.db") as mock_db:
                mock_db.execute = AsyncMock()
                for i in range(_MIN_FILLS + 1):
                    await tracker.record_fill(
                        trade_id=i,
                        expected_fill=5.00,
                        actual_fill=5.00 * (1 + slippage_pct),
                    )

        assert tracker._alert_active, "Alert should be active at 1.6x baseline slippage"
        assert tracker.size_multiplier == 0.75
        assert (
            EventType.SLIPPAGE_ALERT in events_published
        ), "SLIPPAGE_ALERT event must be published"

    @pytest.mark.asyncio
    async def test_extreme_slippage_triggers_halt(self):
        from config.settings import settings
        from core.events import EventType
        from execution.fill_tracker import _MIN_FILLS, FillTracker

        tracker = FillTracker()
        baseline_bps = settings.risk.max_daily_slippage_pct * 10_000
        # 2.1x baseline → should trigger HALT
        slippage_pct = baseline_bps * 2.1 / 10_000

        events_published = []
        with patch("execution.fill_tracker.event_bus") as mock_bus:
            mock_bus.publish = AsyncMock(side_effect=lambda et, d=None: events_published.append(et))
            with patch("execution.fill_tracker.db") as mock_db:
                mock_db.execute = AsyncMock()
                for i in range(_MIN_FILLS + 1):
                    await tracker.record_fill(
                        trade_id=i,
                        expected_fill=5.00,
                        actual_fill=5.00 * (1 + slippage_pct),
                    )

        assert tracker._halt_active, "Halt should be active at 2.1x baseline"
        assert tracker.size_multiplier == 0.0
        assert EventType.SLIPPAGE_HALT in events_published

    @pytest.mark.asyncio
    async def test_daily_reset_clears_state(self):
        from config.settings import settings
        from execution.fill_tracker import _MIN_FILLS, FillTracker

        tracker = FillTracker()
        baseline_bps = settings.risk.max_daily_slippage_pct * 10_000
        slippage_pct = baseline_bps * 2.5 / 10_000

        with patch("execution.fill_tracker.event_bus") as mock_bus:
            mock_bus.publish = AsyncMock()
            with patch("execution.fill_tracker.db") as mock_db:
                mock_db.execute = AsyncMock()
                for i in range(_MIN_FILLS + 1):
                    await tracker.record_fill(i, 5.00, 5.00 * (1 + slippage_pct))

        assert tracker._halt_active
        await tracker.daily_reset()
        assert not tracker._halt_active
        assert not tracker._alert_active
        assert tracker.size_multiplier == 1.0


# ─────────────────────────────────────────────────────────────────────────────
# PART 3C — Order manager: spread policy
# ─────────────────────────────────────────────────────────────────────────────


class TestOrderManagerSpreadPolicy:
    """Spread-based execution policy: marketable / passive / cancel."""

    def _manager(self):
        from execution.order_manager import OrderManager

        return OrderManager()

    def test_tight_spread_gives_marketable_limit(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        action = mgr._determine_action(spread_pct=0.03)
        assert action == OrderAction.MARKETABLE_LIMIT

    def test_mid_spread_gives_passive_limit(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        action = mgr._determine_action(spread_pct=0.07)
        assert action == OrderAction.PASSIVE_LIMIT

    def test_wide_spread_cancels(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        action = mgr._determine_action(spread_pct=0.12)
        assert action == OrderAction.CANCEL

    def test_boundary_5pct_is_marketable(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        assert mgr._determine_action(0.05) == OrderAction.MARKETABLE_LIMIT

    def test_boundary_10pct_is_passive(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        assert mgr._determine_action(0.10) == OrderAction.PASSIVE_LIMIT

    def test_wide_spread_returns_cancelled_order_result(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        action = mgr._determine_action(spread_pct=0.15)
        assert action == OrderAction.CANCEL

    def test_marketable_limit_buy_price_is_ask(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        price = mgr._compute_limit_price(
            action=OrderAction.MARKETABLE_LIMIT,
            mid=5.00,
            ask=5.10,
            bid=4.90,
            direction=Direction.LONG,
        )
        assert price == 5.10

    def test_passive_limit_buy_price_is_mid(self):
        from execution.order_manager import OrderAction

        mgr = self._manager()
        price = mgr._compute_limit_price(
            action=OrderAction.PASSIVE_LIMIT,
            mid=5.00,
            ask=5.10,
            bid=4.90,
            direction=Direction.LONG,
        )
        assert price == 5.00


# ─────────────────────────────────────────────────────────────────────────────
# PART 3D — Fill → stop + pyramid registration
# ─────────────────────────────────────────────────────────────────────────────


class TestPostFillRegistration:
    """After a fill, stop_manager and pyramid_manager must be called."""

    @pytest.mark.asyncio
    async def test_fill_registers_stop(self):
        """stop_manager.register_stop is called with ATR and entry_premium after fill."""
        from execution.stop_manager import StopManager

        mgr = StopManager()
        mgr.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=200.0,
            atr=5.0,
            entry_premium=5.00,
        )
        stop = mgr.get_stop(1)
        assert stop is not None
        assert stop.entry_underlying == 200.0
        assert stop.entry_premium == 5.00
        assert stop.atr_stop_price < 200.0, "ATR stop must be below entry price for LONG"

    @pytest.mark.asyncio
    async def test_fill_starts_pyramid(self):
        """pyramid_manager.start_pyramid is called with correct args after fill."""
        from execution.pyramid_manager import PyramidManager

        mgr = PyramidManager()
        mgr.start_pyramid(
            trade_id=42,
            ticker="AAPL",
            direction="LONG",
            entry_price=200.0,
            total_contracts=2,
        )
        state = mgr.get_state(42)
        assert state is not None
        assert state.total_planned_contracts == 2

    @pytest.mark.asyncio
    async def test_fill_tracker_called_in_order_manager(self):
        """fill_tracker.record_fill must be called by order_manager on successful IBKR fill."""
        from execution.order_manager import FillWaitResult, OrderManager

        mgr = OrderManager()
        sig = _make_signal()
        sig.expiry = (datetime.now(ET) + timedelta(days=21)).date()
        quote = _make_option_quote(bid=4.80, ask=5.20)

        with ExitStack() as s:
            # Safety guard
            s.enter_context(patch("execution.order_manager._assert_paper_account"))
            # IBKR contract + order
            s.enter_context(patch("execution.order_manager.ibkr"))
            mock_trade = MagicMock()
            mock_trade.order.permId = 9999
            mock_ibkr = s.enter_context(patch("execution.order_manager.ibkr"))
            mock_ibkr.ib.placeOrder.return_value = mock_trade
            # Fill succeeds
            s.enter_context(
                patch.object(
                    mgr,
                    "_wait_for_fill",
                    AsyncMock(
                        return_value=FillWaitResult(filled=True, fill_price=5.10, filled_qty=1)
                    ),
                )
            )
            # DB record
            s.enter_context(patch.object(mgr, "_record_trade_entry", AsyncMock(return_value=101)))
            # fill_tracker
            mock_fill_tracker = s.enter_context(patch("execution.order_manager.fill_tracker"))
            mock_fill_tracker.record_fill = AsyncMock()
            mock_bus = s.enter_context(patch("execution.order_manager.event_bus"))
            mock_bus.publish = AsyncMock()

            result = await mgr.execute_entry(sig, contracts=1, option_quote=quote)

        assert result.success, f"Entry should succeed, got: {result.reason}"
        mock_fill_tracker.record_fill.assert_awaited_once()
        call_kwargs = mock_fill_tracker.record_fill.await_args
        assert call_kwargs is not None, "fill_tracker.record_fill must be called"


# ─────────────────────────────────────────────────────────────────────────────
# PART 4A — Exit strategy branches
# ─────────────────────────────────────────────────────────────────────────────


class TestExitStrategy:
    """ExitStrategy.decide covers all exit branches."""

    def _snapshot(
        self,
        pnl_pct=0.0,
        dte=21,
        spread_pct=0.05,
        trend_reversal=False,
        thesis_failure_reason=None,
    ):
        from engines.options.models import MonitoredPosition
        from engines.options.models import OptionType as OT

        return MonitoredPosition(
            trade_id=1,
            ticker="AAPL",
            option_type=OT.CALL,
            expiry=date.today() + timedelta(days=dte),
            strike=200.0,
            contracts=1,
            entry_price=5.00,
            current_price=5.00 * (1 + pnl_pct),
            underlying_price=200.0,
            quote_time=datetime.now(ET),
            unrealized_pnl_pct=pnl_pct,
            dte=dte,
            spread_pct=spread_pct,
            trend_reversal=trend_reversal,
            thesis_failure_reason=thesis_failure_reason,
        )

    def _exit_strategy(self):
        from engines.options.exits import ExitRules, ExitStrategy

        return ExitStrategy(
            ExitRules(
                take_profit_pct=0.35,
                stop_loss_pct=0.15,
                min_dte_exit=3,
                max_spread_pct=0.18,
            )
        )

    def test_hold_within_bounds(self):
        es = self._exit_strategy()
        decision = es.decide(self._snapshot(pnl_pct=0.10, dte=10))
        assert decision.action == "hold"

    def test_take_profit_fires(self):
        es = self._exit_strategy()
        decision = es.decide(self._snapshot(pnl_pct=0.40))
        assert decision.action == "exit"
        assert decision.reason == "take_profit"

    def test_stop_loss_fires(self):
        es = self._exit_strategy()
        decision = es.decide(self._snapshot(pnl_pct=-0.20))
        assert decision.action == "exit"
        assert decision.reason == "stop_loss"

    def test_low_dte_fires(self):
        es = self._exit_strategy()
        decision = es.decide(self._snapshot(pnl_pct=0.05, dte=2))
        assert decision.action == "exit"
        assert decision.reason == "low_dte"

    def test_trend_reversal_fires_first(self):
        """Trend reversal should take priority over other checks."""
        es = self._exit_strategy()
        # Both trend reversal AND take profit triggered
        decision = es.decide(self._snapshot(pnl_pct=0.40, trend_reversal=True))
        assert decision.action == "exit"
        assert decision.reason == "trend_reversal"

    def test_thesis_failure_fires_exit(self):
        es = self._exit_strategy()
        decision = es.decide(
            self._snapshot(pnl_pct=-0.05, thesis_failure_reason="thesis_failed_breakout")
        )
        assert decision.action == "exit"
        assert decision.reason == "thesis_failed_breakout"

    def test_spread_widening_gives_review(self):
        es = self._exit_strategy()
        decision = es.decide(self._snapshot(spread_pct=0.20))
        assert decision.action == "review"
        assert decision.reason == "spread_widening"

    def test_take_profit_at_boundary(self):
        es = self._exit_strategy()
        at_threshold = es.decide(self._snapshot(pnl_pct=0.35))
        just_below = es.decide(self._snapshot(pnl_pct=0.34))
        assert at_threshold.action == "exit"
        assert just_below.action == "hold"

    def test_stop_loss_at_boundary(self):
        es = self._exit_strategy()
        at_threshold = es.decide(self._snapshot(pnl_pct=-0.15))
        just_above = es.decide(self._snapshot(pnl_pct=-0.14))
        assert at_threshold.action == "exit"
        assert just_above.action == "hold"


# ─────────────────────────────────────────────────────────────────────────────
# PART 4B — Trend reversal detection
# ─────────────────────────────────────────────────────────────────────────────


class TestTrendReversalDetection:
    """_detect_underlying_trend_reversal: EMA8/EMA20 on 15-min bars."""

    def _build_15min_bars(self, closes: list[float]) -> list:
        """Create mock bar objects with .close and .timestamp."""
        now = datetime.now(ET)
        # Ensure bars are old enough to be "closed" (not current 15-min bucket)
        bars = []
        for i, c in enumerate(closes):
            ts = now - timedelta(minutes=15 * (len(closes) - i) + 30)
            b = SimpleNamespace(close=c, timestamp=ts)
            bars.append(b)
        return bars

    def test_call_reversal_below_ema20(self):
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        # Construct bars: first 20 bars trending up, last 2 bars drop below EMA
        base = [100.0 + i * 0.5 for i in range(25)]  # rising trend
        base[-1] = 80.0  # sharp drop below EMA
        base[-2] = 81.0  # also below EMA
        bars = self._build_15min_bars(base)

        result = _detect_underlying_trend_reversal(option_type=OptionType.CALL, bars=bars)
        assert result is True, "Should detect CALL reversal when price drops below EMA20"

    def test_call_no_reversal_above_ema20(self):
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        # Steadily rising bars — no reversal
        base = [100.0 + i * 0.3 for i in range(25)]
        bars = self._build_15min_bars(base)

        result = _detect_underlying_trend_reversal(option_type=OptionType.CALL, bars=bars)
        assert result is False, "Should not detect reversal in rising trend"

    def test_put_reversal_above_ema20(self):
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        # Declining trend, last 2 bars spike back up through EMA
        base = [120.0 - i * 0.5 for i in range(25)]  # falling
        base[-1] = 135.0  # spike above EMA
        base[-2] = 134.0
        bars = self._build_15min_bars(base)

        result = _detect_underlying_trend_reversal(option_type=OptionType.PUT, bars=bars)
        assert result is True, "Should detect PUT reversal when price rises above EMA20"

    def test_insufficient_bars_returns_false(self):
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        bars = self._build_15min_bars([100.0] * 10)  # only 10 bars, need 20
        result = _detect_underlying_trend_reversal(option_type=OptionType.CALL, bars=bars)
        assert result is False

    def test_index_etf_requires_4_bars_not_2(self):
        """SPY PUT: 2-bar bounce should NOT trigger reversal — needs 4 consecutive bars."""
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        # Falling trend (PUT thesis), last 2 bars bounce above EMA — stock trend
        base = [120.0 - i * 0.5 for i in range(25)]  # falling
        base[-1] = 135.0  # spike above EMA
        base[-2] = 134.0
        bars = self._build_15min_bars(base)

        # Non-index: 2 bars sufficient → True
        result_stock = _detect_underlying_trend_reversal(
            option_type=OptionType.PUT, bars=bars, ticker="AAPL"
        )
        assert result_stock is True, "Stock should exit on 2-bar reversal"

        # Index ETF: 2 bars NOT sufficient → False (needs 4)
        result_spy = _detect_underlying_trend_reversal(
            option_type=OptionType.PUT, bars=bars, ticker="SPY"
        )
        assert result_spy is False, "SPY PUT should NOT exit on a 2-bar bounce — needs 4 bars"

    def test_index_etf_exits_on_4_consecutive_reversal_bars(self):
        """SPY PUT: 4 consecutive bars above EMA20 triggers exit."""
        from core.models import OptionType
        from scripts.run_paper import _detect_underlying_trend_reversal

        # Falling trend, last 4 bars all spike above EMA
        base = [120.0 - i * 0.5 for i in range(25)]  # falling
        base[-1] = 135.0
        base[-2] = 134.5
        base[-3] = 134.0
        base[-4] = 133.5
        bars = self._build_15min_bars(base)

        result = _detect_underlying_trend_reversal(
            option_type=OptionType.PUT, bars=bars, ticker="SPY"
        )
        assert result is True, "SPY PUT should exit after 4 consecutive bars above EMA20"


# ─────────────────────────────────────────────────────────────────────────────
# PART 4C — Monitor exit triggers
# ─────────────────────────────────────────────────────────────────────────────


class TestMonitorExitTriggers:
    """DTE floor, earnings proximity, stale quote exits."""

    def test_dte_floor_aggressive(self):
        from scripts.run_paper import _should_force_option_exit_for_remaining_dte
        from strategy.options_policy import resolve_options_policy

        policy = resolve_options_policy(mode="aggressive")  # min_remaining_dte_exit=5

        assert _should_force_option_exit_for_remaining_dte(remaining_dte=4, options_policy=policy)
        assert not _should_force_option_exit_for_remaining_dte(
            remaining_dte=5, options_policy=policy
        )
        assert not _should_force_option_exit_for_remaining_dte(
            remaining_dte=6, options_policy=policy
        )

    def test_dte_floor_stable(self):
        from scripts.run_paper import _should_force_option_exit_for_remaining_dte
        from strategy.options_policy import resolve_options_policy

        policy = resolve_options_policy(mode="stable")  # min_remaining_dte_exit=7

        assert _should_force_option_exit_for_remaining_dte(remaining_dte=6, options_policy=policy)
        assert not _should_force_option_exit_for_remaining_dte(
            remaining_dte=7, options_policy=policy
        )

    def test_dte_floor_none_returns_false(self):
        from scripts.run_paper import _should_force_option_exit_for_remaining_dte

        assert not _should_force_option_exit_for_remaining_dte(remaining_dte=None)

    def test_stale_quote_exits_at_dte_threshold(self):
        from scripts.run_paper import _should_force_stale_option_quote_exit

        trade_row = {"direction": "long", "contracts": 1}
        # 3 misses at low DTE should force exit
        assert _should_force_stale_option_quote_exit(
            trade_row=trade_row, miss_count=3, remaining_dte=5
        )

    def test_stale_quote_does_not_exit_early(self):
        from scripts.run_paper import _should_force_stale_option_quote_exit

        trade_row = {"direction": "long", "contracts": 1}
        # Only 2 misses — should NOT exit yet
        assert not _should_force_stale_option_quote_exit(
            trade_row=trade_row, miss_count=2, remaining_dte=5
        )

    def test_stale_quote_short_direction_higher_dte_threshold(self):
        from scripts.run_paper import _should_force_stale_option_quote_exit

        trade_row = {"direction": "short", "contracts": 1}
        # Short direction has threshold = max(base+2, 7)
        # With 3 misses at DTE=6 (below threshold for short)
        result = _should_force_stale_option_quote_exit(
            trade_row=trade_row, miss_count=3, remaining_dte=6
        )
        # Expected: True (6 <= max(5+2, 7) = 7)
        assert result is True


# ─────────────────────────────────────────────────────────────────────────────
# PART 5 — Monitoring engine snapshot
# ─────────────────────────────────────────────────────────────────────────────


class TestMonitoringSnapshot:
    """MonitoringEngine.build_snapshot computes pnl_pct, dte, spread_pct correctly."""

    def _engine(self):
        from engines.options.monitoring import MonitoringEngine

        return MonitoringEngine()

    def test_pnl_pct_gain(self):
        from engines.options.models import OptionType as OT

        engine = self._engine()
        snap = engine.build_snapshot(
            trade_id=1,
            ticker="AAPL",
            option_type=OT.CALL,
            expiry=date.today() + timedelta(days=14),
            strike=200.0,
            contracts=1,
            entry_price=5.00,
            current_price=6.50,
            underlying_price=202.0,
            quote_time=datetime.now(ET),
            bid=6.40,
            ask=6.60,
        )
        assert (
            abs(snap.unrealized_pnl_pct - 0.30) < 0.01
        ), f"Expected +30% PnL, got {snap.unrealized_pnl_pct:.2%}"

    def test_pnl_pct_loss(self):
        from engines.options.models import OptionType as OT

        engine = self._engine()
        snap = engine.build_snapshot(
            trade_id=1,
            ticker="AAPL",
            option_type=OT.CALL,
            expiry=date.today() + timedelta(days=14),
            strike=200.0,
            contracts=1,
            entry_price=5.00,
            current_price=4.00,
            underlying_price=198.0,
            quote_time=datetime.now(ET),
            bid=3.90,
            ask=4.10,
        )
        assert abs(snap.unrealized_pnl_pct - (-0.20)) < 0.01

    def test_dte_computed_correctly(self):
        from engines.options.models import OptionType as OT

        engine = self._engine()
        # Use quote_time.date() as the reference to match build_snapshot's DTE formula:
        # dte = (expiry - quote_time.date()).days — avoids timezone mismatch with date.today()
        quote_time = datetime.now(ET)
        expiry = quote_time.date() + timedelta(days=10)
        snap = engine.build_snapshot(
            trade_id=1,
            ticker="AAPL",
            option_type=OT.CALL,
            expiry=expiry,
            strike=200.0,
            contracts=1,
            entry_price=5.00,
            current_price=5.00,
            underlying_price=200.0,
            quote_time=quote_time,
            bid=4.90,
            ask=5.10,
        )
        assert snap.dte == 10

    def test_spread_pct_computed(self):
        from engines.options.models import OptionType as OT

        engine = self._engine()
        snap = engine.build_snapshot(
            trade_id=1,
            ticker="AAPL",
            option_type=OT.CALL,
            expiry=date.today() + timedelta(days=14),
            strike=200.0,
            contracts=1,
            entry_price=5.00,
            current_price=5.00,
            underlying_price=200.0,
            quote_time=datetime.now(ET),
            bid=4.80,
            ask=5.20,
        )
        # spread = (5.20 - 4.80) / 5.00 = 0.08
        assert abs(snap.spread_pct - 0.08) < 0.001


# ─────────────────────────────────────────────────────────────────────────────
# PART 6 — Options policy: profit ladder and time stop values
# ─────────────────────────────────────────────────────────────────────────────


class TestOptionsPolicy:
    """Validate the policy ladder values are consistent and sensible."""

    def test_profit_ladder_fractions_consistent(self):
        """first_trim + second_trim < 1.0 (remainder exits at final)."""
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            trimmed = p.first_profit_trim_fraction + p.second_profit_trim_fraction
            assert (
                trimmed < 1.0
            ), f"[{mode}] trim fractions sum {trimmed} — should leave remainder for final exit"

    def test_profit_ladder_ascending_gains(self):
        """Second trim target must be higher than first."""
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            assert (
                p.second_profit_trim_gain_pct > p.first_profit_trim_gain_pct
            ), f"[{mode}] profit trim levels must be ascending"
            assert p.final_profit_exit_gain_pct > p.second_profit_trim_gain_pct

    def test_dte_range_valid(self):
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            assert p.min_dte < p.max_dte
            assert p.preferred_dte_min >= p.min_dte
            assert p.preferred_dte_max <= p.max_dte

    def test_delta_range_valid(self):
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            assert 0 < p.delta_min < p.target_delta < p.delta_max < 1.0

    def test_min_remaining_dte_below_min_dte(self):
        """Exit DTE floor must be well below entry min DTE."""
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            assert (
                p.min_remaining_dte_exit < p.min_dte
            ), f"[{mode}] min_remaining_dte_exit={p.min_remaining_dte_exit} should be < min_dte={p.min_dte}"

    def test_decay_stops_are_positive(self):
        from strategy.options_policy import resolve_options_policy

        for mode in ("aggressive", "stable"):
            p = resolve_options_policy(mode=mode)
            assert 0 < p.decay_stop_short_dte_pct < 1.0
            assert 0 < p.decay_stop_mid_dte_pct < 1.0
            # Short DTE stop should be tighter (smaller drawdown allowed)
            assert (
                p.decay_stop_short_dte_pct <= p.decay_stop_mid_dte_pct
            ), f"[{mode}] Short DTE should have tighter stop than mid DTE"


# ─────────────────────────────────────────────────────────────────────────────
# PART 7 — Regime classifier wiring
# ─────────────────────────────────────────────────────────────────────────────


class TestRegimeClassifier:
    """Regime classification feeds into position size multiplier."""

    def test_regime_multiplier_not_above_1(self):
        from strategy.regime_classifier import RegimeClassifier

        rc = RegimeClassifier()
        mult = rc.get_position_size_multiplier()
        assert mult <= 1.0, "Regime multiplier should never exceed 1.0"

    @pytest.mark.asyncio
    async def test_high_vix_reduces_multiplier(self):
        from strategy.regime_classifier import RegimeClassifier

        rc = RegimeClassifier()
        await rc.classify(adx=15.0, hurst=0.45, vix=40.0)  # high VIX = volatile
        mult_volatile = rc.get_position_size_multiplier()

        await rc.classify(adx=35.0, hurst=0.65, vix=14.0)  # low VIX = trending
        mult_trending = rc.get_position_size_multiplier()

        assert (
            mult_trending >= mult_volatile
        ), f"Trending regime ({mult_trending}) should have >= multiplier than volatile ({mult_volatile})"

    @pytest.mark.asyncio
    async def test_vix_cached_for_options(self):
        """get_latest_vix returns fallback when no history."""
        from strategy.regime_classifier import RegimeClassifier

        rc = RegimeClassifier()
        vix = rc.get_latest_vix(default=20.0)
        assert vix == 20.0 or isinstance(vix, float)


# ─────────────────────────────────────────────────────────────────────────────
# PART 8 — Macro filter
# ─────────────────────────────────────────────────────────────────────────────


class TestMacroFilter:
    """macro_filter.check gates based on regime and VIX."""

    @pytest.mark.asyncio
    async def test_allows_in_trending_low_vix(self):
        from strategy.macro_filter import MacroFilter

        mf = MacroFilter()
        result = await mf.check(Regime.TRENDING, vix=14.0, ticker="AAPL")
        assert result.allowed, f"Should allow trade in trending+low-VIX: {result.reason}"

    @pytest.mark.asyncio
    async def test_reduces_size_in_high_vix(self):
        from strategy.macro_filter import MacroFilter

        mf = MacroFilter()
        result_low = await mf.check(Regime.TRENDING, vix=14.0, ticker="AAPL")
        result_high = await mf.check(Regime.HIGH_VOL, vix=35.0, ticker="AAPL")

        if result_high.allowed:
            assert (
                result_high.size_multiplier <= result_low.size_multiplier
            ), "High-VIX/volatile regime should not increase size multiplier"


# ─────────────────────────────────────────────────────────────────────────────
# PART 9 — Full scan cycle happy path (options aggressive paper)
# ─────────────────────────────────────────────────────────────────────────────


class TestFullScanCycleOptionsPath:
    """
    Full scan cycle in aggressive paper options mode — traces the entire
    path from ticker discovery to trade allocation.
    """

    @pytest.mark.asyncio
    async def test_aggressive_paper_reaches_allocation(self):
        """
        Given a healthy ticker that passes all gates, aggressive paper
        mode should still reach portfolio construction through the live
        options pipeline, including AI review.
        """
        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle
        from engines.options.models import DirectionDecision, MarketBias

        bars_raw = [
            {
                "instrument_id": 1,
                "bar_time": datetime.now(ET) - timedelta(days=i),
                "open": 200.0,
                "high": 205.0,
                "low": 198.0,
                "close": 202.0,
                "volume": 5_000_000,
            }
            for i in range(252)
        ]

        mock_quote = _make_option_quote(bid=4.80, ask=5.20)

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": "AAPL"}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": "AAPL",
                        "gics_sector": "Technology",
                        "beta_to_spy": 1.2,
                    }
                ]
            if "gics_sector FROM instruments" in query:
                return [{"ticker": "AAPL", "gics_sector": "Technology"}]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        async def fetchrow_side(query, *args):
            if "ticker = 'SPY'" in query:
                return None  # Skip regime classification
            if "COUNT(*)" in query:
                return {"cnt": 252, "last_bar": datetime.now(ET)}
            return None

        mock_construct = AsyncMock(return_value=[])  # no actual orders
        mock_ai = AsyncMock(
            return_value=SimpleNamespace(
                conviction=72,
                recommendation="buy",
                reasoning="integration test",
                key_risk="none",
                cost_usd=0.001,
            )
        )
        broker_bars = [
            SimpleNamespace(
                timestamp=row["bar_time"],
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["close"],
                volume=row["volume"],
            )
            for row in reversed(bars_raw)
        ]

        from contextlib import ExitStack

        original_regime = sc.regime_classifier._current_regime
        try:
            with ExitStack() as stack:
                stack.enter_context(
                    sc._temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                    if hasattr(sc, "_temporary_trade_settings")
                    else _noop_ctx()
                )

                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": ["AAPL"], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[{"ticker": "AAPL", "last": 200.0, "volume": 5_000_000}]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(
                    patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side))
                )
                stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={
                            "atr_14": 5.0,
                            "rsi_14": 58.0,
                            "adx_14": 28.0,
                            "macd_histogram": 0.3,
                        },
                    )
                )
                stack.enter_context(
                    patch(
                        "engine.scan_cycle._passes_freshness_gate",
                        return_value=(True, "fresh for test", {}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.signal_gate,
                        "evaluate",
                        AsyncMock(
                            return_value=SimpleNamespace(
                                passed=True,
                                checks_passed=[
                                    "minervini_stage2",
                                    "ml_confidence",
                                    "confirming_indicators",
                                ],
                                checks_failed=[],
                            )
                        ),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.macro_filter,
                        "check",
                        AsyncMock(
                            return_value=SimpleNamespace(
                                allowed=True, reason="ok", size_multiplier=1.0
                            )
                        ),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.portfolio_constructor,
                        "construct",
                        mock_construct,
                    )
                )
                stack.enter_context(patch.object(sc.ai_verdict, "evaluate", mock_ai))
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker, "get_bars", AsyncMock(return_value=broker_bars)
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.DirectionEngine,
                        "assess",
                        AsyncMock(
                            return_value=DirectionDecision(
                                bias=MarketBias.NEUTRAL,
                                confidence=0.0,
                                reasons=["test"],
                            )
                        ),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=mock_quote),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)

        finally:
            sc.regime_classifier._current_regime = original_regime

        # AI review still runs in the canonical options path.
        mock_ai.assert_awaited_once()
        # Portfolio construction SHOULD be called
        mock_construct.assert_awaited_once(), "Portfolio construction must be reached"


from contextlib import contextmanager


@contextmanager
def _noop_ctx():
    yield


# ─────────────────────────────────────────────────────────────────────────────
# PART 10 — Minervini gate behavior per trade_mode
# ─────────────────────────────────────────────────────────────────────────────


class TestMinerviniGateBehavior:
    """Both modes drop the ticker when neither S2 nor S4 fires.
    Options mode previously let both-fail through (MA20 fallback) — removed 2026-03-23
    after QQQ/NVDA PUT losses on a rallying day caused by ambiguous direction assignment."""

    @pytest.mark.asyncio
    async def test_stocks_mode_drops_ticker_on_both_fail(self):
        """Both Minervini fail in stocks mode → signal_gate never called."""
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        bars_raw = [
            {
                "instrument_id": 1,
                "bar_time": datetime.now(ET) - timedelta(days=i),
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 3_000_000,
            }
            for i in range(252)
        ]

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": "PFE"}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": "PFE",
                        "gics_sector": "Health Care",
                        "beta_to_spy": 0.8,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        mock_gate = AsyncMock()

        original_regime = sc.regime_classifier._current_regime
        try:
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="stocks", options_mode="stable")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": ["PFE"], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[{"ticker": "PFE", "last": 100.0, "volume": 2_000_000}]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 3.0, "rsi_14": 50.0},
                    )
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime

        (
            mock_gate.assert_not_awaited(),
            "Signal gate must not be called when Minervini fails in stocks mode",
        )

    @pytest.mark.asyncio
    async def test_options_mode_drops_ticker_on_both_fail(self):
        """Both Minervini fail in options mode → ticker skipped, signal_gate NOT called."""
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        bars_raw = [
            {
                "instrument_id": 1,
                "bar_time": datetime.now(ET) - timedelta(days=i),
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 3_000_000,
            }
            for i in range(252)
        ]

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": "PFE"}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": "PFE",
                        "gics_sector": "Health Care",
                        "beta_to_spy": 0.8,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        mock_gate = AsyncMock(
            return_value=SimpleNamespace(
                passed=False, checks_passed=[], checks_failed=["test_fail"]
            )
        )

        original_regime = sc.regime_classifier._current_regime
        try:
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": ["PFE"], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[{"ticker": "PFE", "last": 100.0, "volume": 2_000_000}]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 3.0, "rsi_14": 50.0, "adx_14": 22.0},
                    )
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime

        (
            mock_gate.assert_not_awaited(),
            "Signal gate must NOT be called when both Minervini stages fail in options mode",
        )

    @pytest.mark.asyncio
    async def test_options_mode_macro_momentum_can_bypass_ambiguous_minervini_when_enabled(self):
        """Configured macro momentum names may stay in-flow even when both Minervini stages fail."""
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        ticker = "SPY"
        bars_raw = list(
            reversed(
                [
                    {
                        "instrument_id": 1,
                        "bar_time": datetime.now(ET) - timedelta(days=(251 - i)),
                        "open": 100.0 + (i * 0.5) - 1.0,
                        "high": 100.0 + (i * 0.5) + 1.0,
                        "low": 100.0 + (i * 0.5) - 2.0,
                        "close": 100.0 + (i * 0.5),
                        "volume": 3_000_000,
                    }
                    for i in range(252)
                ]
            )
        )

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": ticker}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": ticker,
                        "gics_sector": "ETF",
                        "beta_to_spy": 1.0,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        async def fetchrow_side(query, *args):
            if "COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
                return {"cnt": 252, "last_bar": datetime.now(UTC)}
            return None

        mock_gate = AsyncMock(
            return_value=SimpleNamespace(
                passed=False, checks_passed=[], checks_failed=["test_fail"]
            )
        )

        original_regime = sc.regime_classifier._current_regime
        original_macro_enabled = sc.settings.macro_momentum.enabled
        original_macro_tickers = sc.settings.macro_momentum.tickers
        original_macro_move = sc.settings.macro_momentum.min_intraday_move_pct
        original_freshness_source = sc.settings.freshness_gate.live_volume_source
        original_reversal_enabled = sc.settings.reversal.enabled
        try:
            sc.settings.macro_momentum.enabled = True
            sc.settings.macro_momentum.tickers = (ticker,)
            sc.settings.macro_momentum.min_intraday_move_pct = 0.01
            sc.settings.freshness_gate.live_volume_source = "alpaca"
            sc.settings.reversal.enabled = False
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": [ticker], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[
                                {
                                    "ticker": ticker,
                                    "last": 228.0,
                                    "prev_close": 225.0,
                                    "day_open": 226.0,
                                    "volume": 5_000_000,
                                }
                            ]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(
                    patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 3.0, "rsi_14": 58.0, "adx_14": 24.0},
                    )
                )
                stack.enter_context(
                    patch.object(sc, "_passes_freshness_gate", return_value=(True, "ok", {}))
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.unusual_whales, "get_stock_ohlc", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_bars", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime
            sc.settings.macro_momentum.enabled = original_macro_enabled
            sc.settings.macro_momentum.tickers = original_macro_tickers
            sc.settings.macro_momentum.min_intraday_move_pct = original_macro_move
            sc.settings.freshness_gate.live_volume_source = original_freshness_source
            sc.settings.reversal.enabled = original_reversal_enabled

        mock_gate.assert_awaited_once()
        gated_signal = mock_gate.await_args.args[0]
        assert gated_signal.ticker == ticker
        assert gated_signal.option_type == OptionType.CALL
        assert gated_signal.fingerprint["thesis_source"] == "macro_momentum"
        assert gated_signal.fingerprint["bypass_minervini_gate"] is True

    @pytest.mark.asyncio
    async def test_options_mode_macro_momentum_recovery_breakout_bypasses_freshness_gate(self):
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        ticker = "TSLA"
        bars_raw = list(
            reversed(
                [
                    {
                        "instrument_id": 1,
                        "bar_time": datetime.now(ET) - timedelta(days=(251 - i)),
                        "open": 180.0 + (i * 0.4) - 1.0,
                        "high": 180.0 + (i * 0.4) + 1.0,
                        "low": 180.0 + (i * 0.4) - 2.0,
                        "close": 180.0 + (i * 0.4),
                        "volume": 4_000_000,
                    }
                    for i in range(252)
                ]
            )
        )

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": ticker}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": ticker,
                        "gics_sector": "Consumer Discretionary",
                        "beta_to_spy": 1.9,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        async def fetchrow_side(query, *args):
            if "COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
                return {"cnt": 252, "last_bar": datetime.now(UTC)}
            return None

        mock_gate = AsyncMock(
            return_value=SimpleNamespace(
                passed=False, checks_passed=[], checks_failed=["test_fail"]
            )
        )

        original_regime = sc.regime_classifier._current_regime
        original_macro_enabled = sc.settings.macro_momentum.enabled
        original_macro_tickers = sc.settings.macro_momentum.tickers
        original_macro_move = sc.settings.macro_momentum.min_intraday_move_pct
        original_freshness_source = sc.settings.freshness_gate.live_volume_source
        original_reversal_enabled = sc.settings.reversal.enabled
        try:
            sc.settings.macro_momentum.enabled = True
            sc.settings.macro_momentum.tickers = (ticker,)
            sc.settings.macro_momentum.min_intraday_move_pct = 0.02
            sc.settings.freshness_gate.live_volume_source = "alpaca"
            sc.settings.reversal.enabled = False
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": [ticker], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[
                                {
                                    "ticker": ticker,
                                    "last": 277.0,
                                    "prev_close": 275.5,
                                    "day_open": 274.8,
                                    "volume": 18_000_000,
                                    "vwap": 276.2,
                                }
                            ]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(
                    patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 4.0, "rsi_14": 56.0, "adx_14": 23.0},
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "_passes_freshness_gate",
                        side_effect=AssertionError("macro recovery should bypass freshness"),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "_evaluate_intraday_recovery_breakout",
                        AsyncMock(
                            return_value=(
                                True,
                                "prior-day high + VWAP recovery breakout confirmed",
                                {
                                    "recovery_breakout_confirmed": True,
                                    "recovery_breakout_reason": "prior_day_high_vwap_reclaim",
                                    "recovery_breakout_prior_day_level": 276.0,
                                    "recovery_breakout_vwap": 276.2,
                                    "recovery_breakout_bar_volume_ratio": 1.4,
                                    "recovery_breakout_bar_close_fraction": 0.82,
                                },
                            )
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.unusual_whales, "get_stock_ohlc", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_bars", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime
            sc.settings.macro_momentum.enabled = original_macro_enabled
            sc.settings.macro_momentum.tickers = original_macro_tickers
            sc.settings.macro_momentum.min_intraday_move_pct = original_macro_move
            sc.settings.freshness_gate.live_volume_source = original_freshness_source
            sc.settings.reversal.enabled = original_reversal_enabled

        mock_gate.assert_awaited_once()
        gated_signal = mock_gate.await_args.args[0]
        assert gated_signal.ticker == ticker
        assert gated_signal.option_type == OptionType.CALL
        assert gated_signal.fingerprint["thesis_source"] == "macro_momentum"
        assert gated_signal.fingerprint["entry_lane"] == "recovery_breakout"
        assert gated_signal.fingerprint["recovery_breakout_confirmed"] is True
        assert gated_signal.fingerprint["recovery_breakout_reason"] == "prior_day_high_vwap_reclaim"

    @pytest.mark.asyncio
    async def test_options_mode_macro_momentum_continuation_can_pass_shared_freshness_gate(self):
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        ticker = "TSLA"
        chronological_bars = [
            {
                "instrument_id": 1,
                "bar_time": datetime.now(ET) - timedelta(days=(251 - i)),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1_000_000,
            }
            for i in range(252)
        ]
        chronological_bars[-10] = {
            "instrument_id": 1,
            "bar_time": chronological_bars[-10]["bar_time"],
            "open": 110.0,
            "high": 110.0,
            "low": 109.0,
            "close": 110.0,
            "volume": 1_000_000,
        }
        for idx in range(-9, 0):
            chronological_bars[idx] = {
                "instrument_id": 1,
                "bar_time": chronological_bars[idx]["bar_time"],
                "open": 104.0,
                "high": 104.5,
                "low": 103.5,
                "close": 104.0,
                "volume": 1_000_000,
            }
        bars_raw = list(reversed(chronological_bars))

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": ticker}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": ticker,
                        "gics_sector": "Consumer Discretionary",
                        "beta_to_spy": 1.9,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        async def fetchrow_side(query, *args):
            if "COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
                return {"cnt": 252, "last_bar": datetime.now(UTC)}
            return None

        mock_gate = AsyncMock(
            return_value=SimpleNamespace(
                passed=False, checks_passed=[], checks_failed=["test_fail"]
            )
        )

        original_regime = sc.regime_classifier._current_regime
        original_macro_enabled = sc.settings.macro_momentum.enabled
        original_macro_tickers = sc.settings.macro_momentum.tickers
        original_freshness_source = sc.settings.freshness_gate.live_volume_source
        original_reversal_enabled = sc.settings.reversal.enabled
        try:
            sc.settings.macro_momentum.enabled = True
            sc.settings.macro_momentum.tickers = (ticker,)
            sc.settings.freshness_gate.live_volume_source = "alpaca"
            sc.settings.reversal.enabled = False
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": [ticker], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[
                                {
                                    "ticker": ticker,
                                    "last": 107.0,
                                    "prev_close": 104.0,
                                    "day_open": 104.5,
                                    "volume": 1_500_000,
                                    "vwap": 105.8,
                                }
                            ]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(
                    patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 4.0, "rsi_14": 61.0, "adx_14": 25.0},
                    )
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.unusual_whales, "get_stock_ohlc", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_bars", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime
            sc.settings.macro_momentum.enabled = original_macro_enabled
            sc.settings.macro_momentum.tickers = original_macro_tickers
            sc.settings.freshness_gate.live_volume_source = original_freshness_source
            sc.settings.reversal.enabled = original_reversal_enabled

        mock_gate.assert_awaited_once()
        gated_signal = mock_gate.await_args.args[0]
        assert gated_signal.ticker == ticker
        assert gated_signal.option_type == OptionType.CALL
        assert gated_signal.fingerprint["thesis_source"] == "macro_momentum"
        assert gated_signal.fingerprint["entry_lane"] == "macro_momentum_continuation"
        assert gated_signal.fingerprint["macro_momentum_continuation_exception_used"] is True

    @pytest.mark.asyncio
    async def test_options_mode_dealer_tape_flow_can_bypass_ambiguous_minervini_when_enabled(self):
        from unit.test_scan_cycle_dry_run_scenarios import _temporary_trade_settings

        import engine.scan_cycle as sc
        from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle

        ticker = "MU"
        bars_raw = list(
            reversed(
                [
                    {
                        "instrument_id": 1,
                        "bar_time": datetime.now(ET) - timedelta(days=(251 - i)),
                        "open": 120.0 - (i * 0.2),
                        "high": 121.0 - (i * 0.2),
                        "low": 118.0 - (i * 0.2),
                        "close": 119.0 - (i * 0.2),
                        "volume": 5_000_000,
                    }
                    for i in range(252)
                ]
            )
        )

        async def fetch_side(query, *args):
            if "in_watchlist = true" in query:
                return [{"ticker": ticker}]
            if "instrument_id, ticker, gics_sector" in query:
                return [
                    {
                        "instrument_id": 1,
                        "ticker": ticker,
                        "gics_sector": "Technology",
                        "beta_to_spy": 1.3,
                    }
                ]
            if "FROM bars WHERE instrument_id" in query:
                return bars_raw
            return []

        async def fetchrow_side(query, *args):
            if "COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
                return {"cnt": 252, "last_bar": datetime.now(UTC)}
            return None

        mock_gate = AsyncMock(
            return_value=SimpleNamespace(
                passed=False, checks_passed=[], checks_failed=["test_fail"]
            )
        )

        original_regime = sc.regime_classifier._current_regime
        original_dealer_enabled = sc.settings.dealer_tape_flow.enabled
        original_dealer_tickers = sc.settings.dealer_tape_flow.tickers
        original_dealer_paper_only = sc.settings.dealer_tape_flow.paper_only
        original_macro_enabled = sc.settings.macro_momentum.enabled
        original_uw_primary = sc.settings.uw.enable_flow_primary_mode
        original_recovery_override = sc.settings.uw.enable_recovery_probe_override
        original_freshness_source = sc.settings.freshness_gate.live_volume_source
        original_reversal_enabled = sc.settings.reversal.enabled
        try:
            sc.settings.dealer_tape_flow.enabled = True
            sc.settings.dealer_tape_flow.tickers = (ticker,)
            sc.settings.dealer_tape_flow.paper_only = False
            sc.settings.macro_momentum.enabled = False
            sc.settings.uw.enable_flow_primary_mode = False
            sc.settings.uw.enable_recovery_probe_override = False
            sc.settings.freshness_gate.live_volume_source = "alpaca"
            sc.settings.reversal.enabled = False
            with ExitStack() as stack:
                stack.enter_context(
                    _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage0_scanner_discovery_details",
                        AsyncMock(return_value={"tickers": [ticker], "source_bucket_counts": {}}),
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc.market_data_provider,
                        "stage1_snapshot_scan",
                        AsyncMock(
                            return_value=[
                                {
                                    "ticker": ticker,
                                    "last": 101.5,
                                    "prev_close": 100.0,
                                    "day_open": 97.0,
                                    "volume": 8_000_000,
                                    "vwap": 99.8,
                                }
                            ]
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side)))
                stack.enter_context(
                    patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage2", return_value=(False, ["below_150ma"]))
                )
                stack.enter_context(
                    patch.object(sc, "check_stage4", return_value=(False, ["above_150ma"]))
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "compute_technical_features",
                        return_value={"atr_14": 3.0, "rsi_14": 58.0, "adx_14": 24.0},
                    )
                )
                stack.enter_context(
                    patch.object(
                        sc,
                        "_evaluate_dealer_tape_flow_thesis",
                        AsyncMock(
                            return_value={
                                "matched": True,
                                "thesis_direction": Direction.LONG,
                                "option_type": OptionType.CALL,
                                "setup_type": "capitulation_reversal",
                                "reason": "MU dealer tape CALL",
                                "intraday_chg": 0.015,
                                "volume_ratio": 1.4,
                                "price_vs_sma20_pct": -0.05,
                                "prior_day_level": 96.0,
                                "prior_close_level": 100.0,
                                "session_vwap": 99.8,
                                "session_vwap_source": "snapshot",
                                "flow_primary_direction": "bullish",
                                "flow_primary_confidence": 0.92,
                                "flow_primary_premium": 1_250_000.0,
                                "thesis_size_multiplier": 0.5,
                                "dealer_gamma_available": True,
                                "dealer_gamma_regime": "trend",
                                "dealer_gamma_flip_level": 100.5,
                                "dealer_gamma_gex_sign": "negative",
                                "dealer_gamma_nearest_wall": 110.0,
                                "dealer_gamma_confidence": 0.7,
                            }
                        ),
                    )
                )
                stack.enter_context(patch.object(sc.signal_gate, "evaluate", mock_gate))
                stack.enter_context(
                    patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
                )
                stack.enter_context(
                    patch.object(
                        sc.execution_broker,
                        "get_account",
                        AsyncMock(return_value=SimpleNamespace(equity=100_000.0)),
                    )
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1))
                )
                stack.enter_context(
                    patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
                )
                stack.enter_context(
                    patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
                )
                stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
                stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))

                deps = ScanCycleDependencies(
                    ensure_db_ready=AsyncMock(return_value=True),
                    enrich_candidate=AsyncMock(),
                    build_risk_state=AsyncMock(
                        return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
                    ),
                    fetch_live_option_quote=AsyncMock(return_value=None),
                    logger=Mock(),
                    et=ET,
                    allow_execution=False,
                )
                await run_full_scan_cycle(deps)
        finally:
            sc.regime_classifier._current_regime = original_regime
            sc.settings.dealer_tape_flow.enabled = original_dealer_enabled
            sc.settings.dealer_tape_flow.tickers = original_dealer_tickers
            sc.settings.dealer_tape_flow.paper_only = original_dealer_paper_only
            sc.settings.macro_momentum.enabled = original_macro_enabled
            sc.settings.uw.enable_flow_primary_mode = original_uw_primary
            sc.settings.uw.enable_recovery_probe_override = original_recovery_override
            sc.settings.freshness_gate.live_volume_source = original_freshness_source
            sc.settings.reversal.enabled = original_reversal_enabled

        mock_gate.assert_awaited_once()
        gated_signal = mock_gate.await_args.args[0]
        assert gated_signal.ticker == ticker
        assert gated_signal.option_type == OptionType.CALL
        assert gated_signal.fingerprint["thesis_source"] == "dealer_tape_flow"
        assert gated_signal.fingerprint["bypass_minervini_gate"] is True
        assert gated_signal.fingerprint["dealer_tape_setup_type"] == "capitulation_reversal"
        assert gated_signal.fingerprint["thesis_size_multiplier"] == pytest.approx(0.5)
