"""
Dry-run integration tests for the credit spread fast path in scan_cycle.

These tests exercise the mechanical_approval_mode credit spread branch with
allow_execution=True, using fully mocked broker/DB/order-manager collaborators.
They verify that:
  1. The right signals route into _fetch_credit_spread_contracts
  2. Contracts are sized and execute_credit_spread_entry is called correctly
  3. No-contract and zero-size cases record hard blocks without executing
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from config.settings import settings
from core.models import OptionQuote, OptionType, Regime, RiskState, Signal
from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle
from execution.order_manager import OrderResult

# ── helpers ──────────────────────────────────────────────────────────────────


def _expiry(days_out: int = 21) -> date:
    return (datetime.now(UTC).date() + timedelta(days=days_out)).isoformat()


def _make_expiry_date(days_out: int = 21) -> date:
    return datetime.now(UTC).date() + timedelta(days=days_out)


def _make_put_quote(
    strike: float = 120.0,
    bid: float = 3.00,
    ask: float = 3.20,
    days_out: int = 21,
    delta: float = -0.25,
) -> OptionQuote:
    exp = _make_expiry_date(days_out)
    mid = (bid + ask) / 2.0
    return OptionQuote(
        instrument_id=1,
        ticker="PFE",
        snapshot_time=datetime.now(UTC),
        expiry=exp,
        strike=strike,
        option_type=OptionType.PUT,
        bid=bid,
        ask=ask,
        mid=mid,
        volume=2000,
        open_interest=1500,
        implied_vol=0.25,
        delta=delta,
        underlying_price=120.0,
    )


def _make_chain_snapshot(strike: float, bid: float, ask: float, days_out: int = 21):
    """Build a SimpleNamespace mimicking an OptionSnapshot with a long-leg PUT."""
    exp = _make_expiry_date(days_out)
    return SimpleNamespace(
        contract=SimpleNamespace(right="P", expiry=exp, strike=strike),
        bid=bid,
        ask=ask,
        volume=800,
        open_interest=600,
        iv=0.22,
        delta=-0.22,
    )


def _make_call_chain_snapshot(strike: float, bid: float, ask: float, days_out: int = 21):
    """Build a SimpleNamespace mimicking an OptionSnapshot with a long-leg CALL."""
    exp = _make_expiry_date(days_out)
    return SimpleNamespace(
        contract=SimpleNamespace(right="C", expiry=exp, strike=strike),
        bid=bid,
        ask=ask,
        volume=800,
        open_interest=600,
        iv=0.22,
        delta=0.22,
    )


def _make_bars(instrument_id: int, count: int = 252) -> list[dict]:
    start = datetime.now(UTC) - timedelta(days=count)
    rows = []
    for i in range(count):
        c = 100.0 + i
        rows.append(
            {
                "instrument_id": instrument_id,
                "bar_time": start + timedelta(days=i),
                "open": c - 1.0,
                "high": c + 1.0,
                "low": c - 2.0,
                "close": c,
                "volume": 1_000_000,
            }
        )
    rows.reverse()
    return rows


# ── settings context managers ─────────────────────────────────────────────────


def _set(section_name: str, field_name: str, value):
    return getattr(settings, section_name), field_name, value


class _SettingsPatch:
    """Context manager that temporarily overrides settings fields."""

    def __init__(self, **kwargs):
        # kwargs are "section__field": value
        self._overrides = kwargs
        self._originals = {}

    def __enter__(self):
        for key, value in self._overrides.items():
            section_name, field_name = key.split("__", 1)
            section = getattr(settings, section_name)
            self._originals[key] = getattr(section, field_name)
            setattr(section, field_name, value)
        # Handle top-level fields too
        return self

    def __exit__(self, *_):
        for key, orig in self._originals.items():
            section_name, field_name = key.split("__", 1)
            setattr(getattr(settings, section_name), field_name, orig)


class _TopLevelSettingsPatch:
    """Context manager that temporarily overrides top-level settings fields."""

    def __init__(self, **kwargs):
        self._overrides = kwargs
        self._originals = {}

    def __enter__(self):
        for key, value in self._overrides.items():
            self._originals[key] = getattr(settings, key)
            setattr(settings, key, value)
        return self

    def __exit__(self, *_):
        for key, orig in self._originals.items():
            setattr(settings, key, orig)


# ── shared async helper ───────────────────────────────────────────────────────


async def _run_credit_spread_cycle(
    *,
    expression_type: str = "bull_put_spread",
    short_quote: OptionQuote | None,
    long_chain_snaps: list,
    order_result: OrderResult | None = None,
    stage2_result: tuple = (True, []),
    stage4_result: tuple = (False, ["not bearish"]),
) -> SimpleNamespace:
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    original_bucket = getattr(sc.regime_classifier, "_last_vix_bucket", "UNKNOWN")
    original_reason = getattr(sc.regime_classifier, "_last_classification_reason", "unclassified")

    if order_result is None:
        order_result = OrderResult(
            success=True,
            trade_id=42,
            fill_price=1.80,
            contracts=2,
            slippage=0.0,
            action_taken="credit_spread_entry",
            reason="ok",
        )

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        sc.regime_classifier._last_vix_bucket = "NORMAL"
        sc.regime_classifier._last_classification_reason = "legacy_percentile"
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bars(args[0])
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    def mock_annotate(sig):
        sig.fingerprint["expression_type"] = expression_type
        sig.fingerprint["expression_state"] = "late_stable"
        sig.fingerprint["expression_confidence"] = 0.65
        sig.fingerprint["legacy_expression_type"] = "long_call"
        sig.fingerprint["setup_type"] = "continuation"
        sig.fingerprint["bars_since_event"] = 3
        sig.fingerprint["entry_lane"] = "confirmed_continuation"
        sig.fingerprint["hv_20"] = 0.20  # realistic HV so IV/HV gate (2.0x) does not fire

    async def fetch_quote_side_effect(sig, snapshot_price):
        # Return short-leg quote only when fetching PUT (credit spread path)
        if sig.option_type == OptionType.PUT:
            return short_quote
        # Preflight call for CALL: return None (doesn't block gate)
        return None

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
        ),
        fetch_live_option_quote=AsyncMock(side_effect=fetch_quote_side_effect),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    gate_result = SimpleNamespace(
        passed=True,
        checks_passed=["minervini_stage2"],
        checks_failed=[],
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _TopLevelSettingsPatch(
                    trade_mode="options",
                )
            )
            stack.enter_context(
                _SettingsPatch(
                    options__options_mode="aggressive",
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=True,
                    trade_expression__enabled=True,
                    trade_expression__enable_credit_spreads=True,
                    trade_expression__shadow_mode=False,
                    unusual_whales__enabled=False,
                    macro_momentum__enabled=False,
                    whale_engine__enabled=False,
                    dealer_tape_flow__enabled=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0, "hv_20": 0.20},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=stage2_result))
            stack.enter_context(patch.object(sc, "check_stage4", return_value=stage4_result))
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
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
            mock_get_chain = stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_option_chain",
                    AsyncMock(return_value=long_chain_snaps),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(sc.signal_gate, "evaluate", AsyncMock(return_value=gate_result))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle.annotate_signal_with_trade_expression",
                    side_effect=mock_annotate,
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
            )
            mock_send_summary = stack.enter_context(
                patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock())
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute_cs = stack.enter_context(
                patch.object(
                    sc.order_manager,
                    "execute_credit_spread_entry",
                    AsyncMock(return_value=order_result),
                )
            )
            # Block normal execution path (should never fire for credit spread signals)
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)

    finally:
        sc.regime_classifier._current_regime = original_regime
        sc.regime_classifier._last_vix_bucket = original_bucket
        sc.regime_classifier._last_classification_reason = original_reason

    return SimpleNamespace(
        deps=deps,
        mock_signal_gate=mock_signal_gate,
        mock_get_chain=mock_get_chain,
        mock_execute_cs=mock_execute_cs,
        mock_finish_cycle=mock_finish_cycle,
        mock_send_summary=mock_send_summary,
        logger=logger,
    )


# ── tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bull_put_spread_executes_in_mechanical_mode():
    """
    Happy path: CALL signal with expression_type=bull_put_spread triggers the
    credit spread fast path, fetches PUT contracts, sizes, and calls execute_credit_spread_entry.
    """
    short_quote = _make_put_quote(strike=115.0, bid=3.00, ask=3.20)
    # Long leg at 110.0 (5-point spread width)
    long_snaps = [_make_chain_snapshot(strike=110.0, bid=0.95, ask=1.00)]

    result = await _run_credit_spread_cycle(
        expression_type="bull_put_spread",
        short_quote=short_quote,
        long_chain_snaps=long_snaps,
    )

    # execute_credit_spread_entry was called exactly once
    result.mock_execute_cs.assert_awaited_once()
    call_kwargs = result.mock_execute_cs.await_args.kwargs
    assert call_kwargs["contracts"] >= 1
    assert call_kwargs["short_quote"].strike == 115.0
    assert call_kwargs["short_quote"].option_type == OptionType.PUT
    assert call_kwargs["long_quote"].strike == 110.0
    assert abs(call_kwargs["spread_width"] - 5.0) < 0.01
    # Net credit = short_bid - long_ask = 3.00 - 1.10 = 1.90
    assert call_kwargs["structure_plan"].family == "credit_spread"
    assert call_kwargs["structure_plan"].expression_type == "bull_put_spread"

    # Cycle completed — credit spread counted as executed
    result.mock_finish_cycle.assert_awaited_once()
    finish_kwargs = result.mock_finish_cycle.await_args.kwargs
    assert finish_kwargs["trades_executed_count"] == 1
    # Credit spread skips ai_approved list → triggers mechanical preflight skip reason
    assert "Mechanical preflight did not approve" in (finish_kwargs["skipped_reason"] or "")

    # Chain was fetched for the long leg
    result.mock_get_chain.assert_awaited_once_with("PFE")


@pytest.mark.asyncio
async def test_bear_call_spread_executes_in_mechanical_mode():
    """
    PUT signal with expression_type=bear_call_spread triggers CALL credit spread.
    Short leg = CALL, long leg = CALL at higher strike.
    """
    exp = _make_expiry_date(21)
    mid = (2.50 + 2.70) / 2.0
    short_call_quote = OptionQuote(
        instrument_id=1,
        ticker="PFE",
        snapshot_time=datetime.now(UTC),
        expiry=exp,
        strike=125.0,
        option_type=OptionType.CALL,
        bid=2.50,
        ask=2.70,
        mid=mid,
        volume=1500,
        open_interest=1200,
        implied_vol=0.23,
        delta=0.25,
        underlying_price=120.0,
    )
    long_call_snaps = [_make_call_chain_snapshot(strike=130.0, bid=0.90, ask=0.95)]

    async def fetch_quote_bear_call(sig, snapshot_price):
        # Return CALL quote when fetching CALL type (credit spread short leg for bear_call)
        if sig.option_type == OptionType.CALL:
            return short_call_quote
        return None

    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    order_result = OrderResult(
        success=True,
        trade_id=43,
        fill_price=1.50,
        contracts=3,
        slippage=0.0,
        action_taken="credit_spread_entry",
        reason="ok",
    )

    def mock_annotate_bear_call(sig):
        sig.fingerprint["expression_type"] = "bear_call_spread"
        sig.fingerprint["expression_state"] = "late_stable"
        sig.fingerprint["expression_confidence"] = 0.63
        sig.fingerprint["legacy_expression_type"] = "long_put"
        sig.fingerprint["setup_type"] = "continuation"
        sig.fingerprint["bars_since_event"] = 3
        sig.fingerprint["entry_lane"] = "confirmed_continuation"
        sig.fingerprint["hv_20"] = 0.20  # realistic HV so IV/HV gate (2.0x) does not fire

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bars(args[0])
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
        ),
        fetch_live_option_quote=AsyncMock(side_effect=fetch_quote_bear_call),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )
    gate_result = SimpleNamespace(passed=True, checks_passed=["minervini_stage4"], checks_failed=[])

    try:
        with ExitStack() as stack:
            stack.enter_context(_TopLevelSettingsPatch(trade_mode="options"))
            stack.enter_context(
                _SettingsPatch(
                    options__options_mode="aggressive",
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=True,
                    trade_expression__enabled=True,
                    trade_expression__enable_credit_spreads=True,
                    trade_expression__shadow_mode=False,
                    unusual_whales__enabled=False,
                    macro_momentum__enabled=False,
                    whale_engine__enabled=False,
                    dealer_tape_flow__enabled=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 40.0, "adx_14": 30.0, "hv_20": 0.20},
                )
            )
            stack.enter_context(
                patch.object(sc, "check_stage2", return_value=(False, ["not bullish"]))
            )
            stack.enter_context(patch.object(sc, "check_stage4", return_value=(True, [])))
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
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
            mock_get_chain = stack.enter_context(
                patch.object(
                    sc.execution_broker, "get_option_chain", AsyncMock(return_value=long_call_snaps)
                )
            )
            stack.enter_context(
                patch.object(sc.signal_gate, "evaluate", AsyncMock(return_value=gate_result))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle.annotate_signal_with_trade_expression",
                    side_effect=mock_annotate_bear_call,
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=124))
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
            )
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute_cs = stack.enter_context(
                patch.object(
                    sc.order_manager,
                    "execute_credit_spread_entry",
                    AsyncMock(return_value=order_result),
                )
            )
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_execute_cs.assert_awaited_once()
    call_kwargs = mock_execute_cs.await_args.kwargs
    assert call_kwargs["contracts"] >= 1
    assert call_kwargs["short_quote"].strike == 125.0
    assert call_kwargs["short_quote"].option_type == OptionType.CALL
    assert call_kwargs["long_quote"].strike == 130.0
    assert abs(call_kwargs["spread_width"] - 5.0) < 0.01
    assert call_kwargs["structure_plan"].expression_type == "bear_call_spread"

    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 1

    mock_get_chain.assert_awaited_once_with("PFE")


@pytest.mark.asyncio
async def test_credit_spread_hard_blocks_when_chain_empty():
    """
    If get_option_chain returns [] (no long leg available), the credit spread
    path records a hard block and does NOT call execute_credit_spread_entry.
    """
    short_quote = _make_put_quote(strike=120.0, bid=3.00, ask=3.20)

    result = await _run_credit_spread_cycle(
        expression_type="bull_put_spread",
        short_quote=short_quote,
        long_chain_snaps=[],  # no chain → no long leg
    )

    result.mock_execute_cs.assert_not_awaited()
    result.mock_finish_cycle.assert_awaited_once()
    assert result.mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0


@pytest.mark.asyncio
async def test_credit_spread_hard_blocks_when_short_leg_unavailable():
    """
    If fetch_live_option_quote returns None for the short leg, the credit spread
    path records a hard block without calling execute_credit_spread_entry.
    """
    result = await _run_credit_spread_cycle(
        expression_type="bull_put_spread",
        short_quote=None,  # no short leg quote
        long_chain_snaps=[_make_chain_snapshot(strike=115.0, bid=0.90, ask=1.10)],
    )

    result.mock_execute_cs.assert_not_awaited()
    result.mock_finish_cycle.assert_awaited_once()
    assert result.mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0


@pytest.mark.asyncio
async def test_credit_spread_hard_blocks_when_credit_too_small_for_width():
    short_quote = _make_put_quote(strike=115.0, bid=1.00, ask=1.20)

    result = await _run_credit_spread_cycle(
        expression_type="bull_put_spread",
        short_quote=short_quote,
        long_chain_snaps=[_make_chain_snapshot(strike=110.0, bid=0.70, ask=0.80)],
    )

    result.mock_execute_cs.assert_not_awaited()
    result.mock_finish_cycle.assert_awaited_once()
    assert result.mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0


@pytest.mark.asyncio
async def test_credit_spread_hard_blocks_when_b1_eligibility_fails():
    import engine.scan_cycle as sc

    short_quote = _make_put_quote(strike=115.0, bid=3.00, ask=3.20)
    long_snaps = [_make_chain_snapshot(strike=110.0, bid=0.95, ask=1.00)]

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bars(args[0])
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    def mock_annotate(sig):
        sig.fingerprint.update(
            {
                "expression_type": "bull_put_spread",
                "expression_state": "early_breakout",
                "expression_confidence": 0.65,
                "legacy_expression_type": "long_call",
                "setup_type": "impulse",
                "bars_since_event": 0,
                "entry_lane": "fresh_breakout",
            }
        )

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
        ),
        fetch_live_option_quote=AsyncMock(
            side_effect=lambda sig, snapshot_price: short_quote
            if sig.option_type == OptionType.PUT
            else None
        ),
        logger=Mock(info=Mock(), warning=Mock(), error=Mock()),
        et=UTC,
        allow_execution=True,
    )
    gate_result = SimpleNamespace(passed=True, checks_passed=["minervini_stage4"], checks_failed=[])

    try:
        with ExitStack() as stack:
            stack.enter_context(_TopLevelSettingsPatch(trade_mode="options"))
            stack.enter_context(
                _SettingsPatch(
                    options__options_mode="aggressive",
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=True,
                    trade_expression__enabled=True,
                    trade_expression__enable_credit_spreads=True,
                    trade_expression__shadow_mode=False,
                    unusual_whales__enabled=False,
                    macro_momentum__enabled=False,
                    whale_engine__enabled=False,
                    dealer_tape_flow__enabled=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0, "hv_20": 0.20},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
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
            mock_get_chain = stack.enter_context(
                patch.object(
                    sc.execution_broker, "get_option_chain", AsyncMock(return_value=long_snaps)
                )
            )
            stack.enter_context(
                patch.object(sc.signal_gate, "evaluate", AsyncMock(return_value=gate_result))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle.annotate_signal_with_trade_expression",
                    side_effect=mock_annotate,
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=126))
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
            )
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute_cs = stack.enter_context(
                patch.object(sc.order_manager, "execute_credit_spread_entry", AsyncMock())
            )
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_execute_cs.assert_not_awaited()
    mock_get_chain.assert_not_awaited()
    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0


@pytest.mark.asyncio
async def test_credit_spread_shadow_mode_does_not_execute():
    """
    When shadow_mode=True, the credit spread fast path is skipped entirely.
    The signal falls through to the normal single-leg mechanical path.
    """
    import engine.scan_cycle as sc

    long_snaps = [_make_chain_snapshot(strike=115.0, bid=0.90, ask=1.10)]

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bars(args[0])
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100_000.0, account_peak=100_000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=None),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )
    gate_result = SimpleNamespace(passed=True, checks_passed=["minervini_stage2"], checks_failed=[])

    try:
        with ExitStack() as stack:
            stack.enter_context(_TopLevelSettingsPatch(trade_mode="options"))
            stack.enter_context(
                _SettingsPatch(
                    options__options_mode="aggressive",
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=True,
                    trade_expression__enabled=True,
                    trade_expression__enable_credit_spreads=True,
                    trade_expression__shadow_mode=True,  # shadow mode ON
                    unusual_whales__enabled=False,
                    macro_momentum__enabled=False,
                    whale_engine__enabled=False,
                    dealer_tape_flow__enabled=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0, "hv_20": 0.20},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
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
                patch.object(
                    sc.execution_broker, "get_option_chain", AsyncMock(return_value=long_snaps)
                )
            )
            stack.enter_context(
                patch.object(sc.signal_gate, "evaluate", AsyncMock(return_value=gate_result))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle.annotate_signal_with_trade_expression",
                    side_effect=lambda sig: sig.fingerprint.update(
                        {
                            "expression_type": "bull_put_spread",
                            "expression_state": "late_stable",
                            "expression_confidence": 0.65,
                            "legacy_expression_type": "long_call",
                            "setup_type": "continuation",
                            "bars_since_event": 3,
                            "entry_lane": "confirmed_continuation",
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=125))
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock())
            )
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute_cs = stack.enter_context(
                patch.object(sc.order_manager, "execute_credit_spread_entry", AsyncMock())
            )
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    # Shadow mode: credit spread fast path is skipped, no execution
    mock_execute_cs.assert_not_awaited()
    mock_finish_cycle.assert_awaited_once()


# ── Move-type gate unit tests (velocity, IV/HV, earnings, classifier) ────────


def _make_signal_with_intraday(
    intraday_chg: float, expression_type: str = "bull_put_spread"
) -> Signal:
    from datetime import UTC, date, datetime

    from core.models import Direction, OptionType, Regime

    return Signal(
        instrument_id=1,
        ticker="NKTR",
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        strike=105.0,
        expiry=date(2026, 5, 15),
        dte=25,
        ml_confidence=0.70,
        confirming_indicators=[],
        expected_return=None,
        risk_score=0.3,
        execution_cost=0.05,
        alpha_score=0.65,
        regime=Regime.TRENDING,
        fingerprint={
            "expression_type": expression_type,
            "entry_intraday_chg": intraday_chg,
        },
        signal_time=datetime.now(UTC),
    )


def test_validate_credit_spread_entry_blocks_on_high_intraday_velocity():
    # NKTR +19% scenario: net_credit > 0, credit ratio > 30%, but velocity exceeds 5% gate.
    from unittest.mock import patch

    from engine.scan_cycle import _validate_credit_spread_entry

    # short bid=5.70, long ask=5.30 → net_credit=0.40, credit/width=8%
    # credit ratio check would fail, but velocity check fires FIRST in the function.
    short_quote = _make_put_quote(strike=105.0, bid=5.70, ask=5.90)
    long_quote = _make_put_quote(strike=100.0, bid=5.00, ask=5.30)
    sig = _make_signal_with_intraday(intraday_chg=0.19)

    with patch.object(
        settings.trade_expression,
        "credit_spread_max_stock_intraday_move_pct",
        0.05,
        create=False,
    ):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=101.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
        )

    assert result is not None
    assert "intraday move" in result
    assert "19" in result  # shows the actual move in the message


def test_validate_credit_spread_entry_passes_on_low_intraday_velocity():
    # Stock only up 2% — well under 5% gate. Uses a permissive policy so
    # liquidity filters don't fire, letting us verify the velocity gate alone.
    from unittest.mock import patch

    from engine.scan_cycle import _validate_credit_spread_entry

    # short bid=3.00, long ask=1.20 → net_credit=1.80, credit/width=36% > 30% ✓
    short_quote = _make_put_quote(strike=115.0, bid=3.00, ask=3.20)
    long_quote = _make_put_quote(strike=110.0, bid=1.20, ask=1.40)
    sig = _make_signal_with_intraday(intraday_chg=0.02)

    with (
        patch.object(
            settings.trade_expression,
            "credit_spread_max_stock_intraday_move_pct",
            0.05,
            create=False,
        ),
        patch("engine.scan_cycle._resolve_active_options_policy", return_value=None),
    ):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
        )

    assert result is None  # velocity gate does not fire on a calm stock


def test_validate_credit_spread_entry_blocks_on_high_iv_hv_ratio():
    # NKTR-style: options pricing 2.3x historical vol → event/discovery move detected.
    # short_iv=0.92, hv_20=0.40 → iv_hv_ratio=2.3 > 2.0 → block [event]
    from engine.scan_cycle import _validate_credit_spread_entry

    # Good economics: short bid=3.20, long ask=1.20 → net_credit=2.00, credit/width=40% > 30% ✓
    # IV/HV gate fires before credit-to-width is checked.
    short_quote = _make_put_quote(strike=115.0, bid=3.20, ask=3.40, days_out=21)
    long_quote = _make_put_quote(strike=110.0, bid=0.90, ask=1.20, days_out=21)
    sig = _make_signal_with_intraday(intraday_chg=0.03)  # calm intraday — only IV gate fires

    with patch("engine.scan_cycle._resolve_active_options_policy", return_value=None):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
            hv_20=0.40,
            short_iv=0.92,  # 2.3x ratio
        )

    assert result is not None
    assert "IV/HV" in result
    assert "[event]" in result
    assert "2.3x" in result


def test_validate_credit_spread_entry_blocks_on_earnings_proximity():
    # Earnings in 5 days: binary event imminent. Even with calm IV and low intraday move.
    from engine.scan_cycle import _validate_credit_spread_entry

    short_quote = _make_put_quote(strike=115.0, bid=3.20, ask=3.40, days_out=21)
    long_quote = _make_put_quote(strike=110.0, bid=0.90, ask=1.20, days_out=21)
    sig = _make_signal_with_intraday(intraday_chg=0.01)  # calm stock

    with patch("engine.scan_cycle._resolve_active_options_policy", return_value=None):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
            hv_20=0.30,
            short_iv=0.35,  # iv_hv_ratio=1.17 — below 2.0, only earnings gate fires
            days_to_earnings=5,
        )

    assert result is not None
    assert "earnings" in result
    assert "[event]" in result
    assert "5d" in result


def test_validate_credit_spread_entry_passes_outside_earnings_window():
    # Earnings in 20 days: outside 14-day gate, should not block.
    from engine.scan_cycle import _validate_credit_spread_entry

    short_quote = _make_put_quote(strike=115.0, bid=3.20, ask=3.40, days_out=21)
    long_quote = _make_put_quote(strike=110.0, bid=0.90, ask=1.20, days_out=21)
    sig = _make_signal_with_intraday(intraday_chg=0.01)

    with patch("engine.scan_cycle._resolve_active_options_policy", return_value=None):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
            hv_20=0.30,
            short_iv=0.35,
            days_to_earnings=20,  # outside 14-day gate
        )

    assert result is None  # earnings gate does not fire at 20 days out


def test_validate_credit_spread_entry_blocks_on_high_short_delta():
    from engine.scan_cycle import _validate_credit_spread_entry

    short_quote = _make_put_quote(strike=115.0, bid=2.40, ask=2.60, delta=-0.36)
    long_quote = _make_put_quote(strike=110.0, bid=0.60, ask=0.80, delta=-0.15)
    sig = _make_signal_with_intraday(intraday_chg=0.01)

    with patch("engine.scan_cycle._resolve_active_options_policy", return_value=None):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
        )

    assert result is not None
    assert "delta too high" in result
    assert "0.36 > 0.30" in result


def test_validate_credit_spread_entry_blocks_on_non_positive_ev():
    from engine.scan_cycle import _validate_credit_spread_entry

    short_quote = _make_put_quote(strike=115.0, bid=1.60, ask=1.80, delta=-0.30)
    long_quote = _make_put_quote(strike=110.0, bid=0.00, ask=0.10, delta=-0.10)
    sig = _make_signal_with_intraday(intraday_chg=0.01)

    with patch("engine.scan_cycle._resolve_active_options_policy", return_value=None):
        result = _validate_credit_spread_entry(
            sig=sig,
            snapshot_price=116.0,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
            options_policy=None,
        )

    assert result is not None
    assert "expected value too low" in result
