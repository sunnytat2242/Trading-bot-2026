from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from zoneinfo import ZoneInfo

from config.settings import settings
from core.models import Bar, OptionQuote, OptionType, PortfolioGreekSnapshot, Regime, RiskState
from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle
from engine.whale_engine import WhaleReversalResult
from engines.options.models import DirectionDecision, MarketBias, ReversalInfo
from risk.portfolio_risk import PortfolioCheckResult
from strategy.options_policy import resolve_options_policy


@dataclass(frozen=True)
class ScenarioTickerConfig:
    ticker: str
    stage2_pass: bool
    stage4_pass: bool
    snapshot_price: float = 120.0
    snapshot_volume: int = 2_000_000
    bars_rows: list[dict] | None = None
    features: dict[str, object] = field(default_factory=dict)
    enrichment: dict[str, object] = field(default_factory=dict)
    ai_verdict: object | None = None
    macro_result: object | None = None
    option_quote: object | None = None
    gics_sector: str = "Technology"
    beta_to_spy: float = 1.0
    freshness_override: tuple[bool, str, dict] | None = None
    portfolio_check_result: PortfolioCheckResult | None = None
    use_real_portfolio_check: bool = False
    use_real_stage_checks: bool = False
    use_real_features: bool = False
    use_real_late_contract_check: bool = False


@dataclass(frozen=True)
class ScenarioConfig:
    name: str
    tickers: tuple[ScenarioTickerConfig, ...]
    direction_decision: DirectionDecision | None = None
    reversal_whale_result: WhaleReversalResult | None = None
    now_et: datetime = datetime(2026, 3, 30, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    live_positions: tuple[object, ...] = ()
    open_reversal_tickers: frozenset[str] = frozenset()
    enable_whale_filter: bool = True
    enable_reversal_confirmation: bool = False
    risk_state: RiskState = field(
        default_factory=lambda: RiskState(account_value=100_000.0, account_peak=100_000.0)
    )
    account_equity: float = 100_000.0
    db_watchlist_tickers: tuple[str, ...] = ()
    options_policy_override: object | None = None
    allow_execution: bool = False


@dataclass
class ScenarioTickerTrace:
    signal: object | None = None
    gate_result: object | None = None
    gate_candidate_option_exposure: object | None = None
    open_reversal_count_at_gate: int | None = None
    freshness_passed: bool | None = None
    freshness_reason: str | None = None
    freshness_meta: dict[str, object] = field(default_factory=dict)
    enrichment: dict[str, object] | None = None
    ai_verdict: object | None = None
    ai_trade_context: dict[str, object] | None = None
    ai_rejection_reason: str | None = None
    macro_result: object | None = None
    macro_block_reason: str | None = None
    whale_result: object | None = None
    pre_execute_allowed: bool | None = None
    pre_execute_reason: str | None = None
    allocated: bool = False
    executed: bool = False
    execution_result: object | None = None
    final_stage: str | None = None
    final_rejection_reason: str | None = None
    htf_penalty_applied: bool | None = None
    htf_penalty_multiplier: float | None = None
    whale_size_boost_applied: bool | None = None
    whale_size_boost_multiplier: float | None = None
    vix_multiplier_effect_present: bool | None = None
    vix_multiplier: float | None = None
    confirmation_multiplier_effect_present: bool | None = None
    confirmation_multiplier: float | None = None

    @property
    def option_type(self) -> str | None:
        if self.signal is None or getattr(self.signal, "option_type", None) is None:
            return None
        return self.signal.option_type.name

    @property
    def is_reversal_trade(self) -> bool:
        if self.signal is None:
            return False
        fingerprint = getattr(self.signal, "fingerprint", {}) or {}
        return bool(fingerprint.get("is_reversal_trade", False))

    @property
    def whale_filter_reason(self) -> str | None:
        if self.whale_result is None:
            return None
        return str(getattr(self.whale_result, "reason", "") or "")

    @property
    def whale_filter_blocked(self) -> bool | None:
        if self.whale_result is None:
            return None
        return not bool(getattr(self.whale_result, "allow", False))

    @property
    def sizing_path(self) -> str | None:
        if self.signal is None:
            return None
        return "reversal" if self.is_reversal_trade else "normal"


@dataclass
class ScenarioRunResult:
    config: ScenarioConfig
    scan_summary: dict[str, object]
    skipped_reason: str | None
    traces: dict[str, ScenarioTickerTrace]
    allocations: list[object]
    sent_scan_summary: bool

    def trace(self, ticker: str) -> ScenarioTickerTrace:
        return self.traces[ticker]


def make_direction_decision(
    *,
    bias: MarketBias,
    confidence: float = 0.85,
    structural_bias: MarketBias | None = None,
    intraday_conflict: bool = False,
    reversal_type: str | None = None,
    reversal_strength: float = 0.72,
    vix_level: float = 18.0,
) -> DirectionDecision:
    reversal_info = None
    if reversal_type is not None:
        reversal_info = ReversalInfo(
            reversal_type=reversal_type,
            strength=reversal_strength,
            signals=["spy_tape", "rsi_extreme"],
        )
    return DirectionDecision(
        bias=bias,
        confidence=confidence,
        reasons=["scenario_test"],
        intraday_conflict=intraday_conflict,
        structural_bias=structural_bias or bias,
        reversal_info=reversal_info,
        vix_level=vix_level,
    )


def make_ai_verdict(
    *,
    conviction: int = 78,
    recommendation: str = "buy",
    verdict: str = "approve",
    reasoning: str = "scenario approval",
    key_risk: str = "none",
) -> object:
    return SimpleNamespace(
        conviction=conviction,
        recommendation=recommendation,
        verdict=verdict,
        cost_usd=0.001,
        reasoning=reasoning,
        key_risk=key_risk,
    )


def make_macro_result(
    *,
    allowed: bool = True,
    reason: str = "macro_ok",
    size_multiplier: float = 1.0,
) -> object:
    return SimpleNamespace(
        allowed=allowed,
        reason=reason,
        size_multiplier=size_multiplier,
    )


def make_option_quote(
    *,
    ticker: str = "TEST",
    instrument_id: int = 1,
    option_type: OptionType = OptionType.CALL,
    snapshot_time: datetime | None = None,
    expiry: date | None = None,
    strike: float | None = None,
    underlying_price: float = 120.0,
    ask: float = 5.0,
    bid: float = 4.9,
    volume: int = 300,
    open_interest: int = 1_200,
    implied_vol: float = 0.30,
    delta: float | None = 0.55,
    gamma: float | None = 0.02,
    theta: float | None = -0.04,
    vega: float | None = 0.11,
    available_greeks: tuple[str, ...] = ("delta", "gamma", "theta", "vega"),
) -> OptionQuote:
    snapshot_ts = snapshot_time or datetime(2026, 3, 30, 14, 0, tzinfo=UTC)
    expiry_date = expiry or (snapshot_ts.date() + timedelta(days=21))
    return OptionQuote(
        instrument_id=instrument_id,
        ticker=ticker,
        snapshot_time=snapshot_ts,
        expiry=expiry_date,
        strike=float(strike if strike is not None else round(underlying_price)),
        option_type=option_type,
        bid=bid,
        ask=ask,
        mid=(ask + bid) / 2.0,
        last=(ask + bid) / 2.0,
        volume=volume,
        open_interest=open_interest,
        implied_vol=implied_vol,
        delta=float(delta or 0.0),
        gamma=float(gamma or 0.0),
        theta=float(theta or 0.0),
        vega=float(vega or 0.0),
        underlying_price=underlying_price,
        available_greeks=available_greeks,
        source="scenario",
    )


def bullish_features() -> dict[str, object]:
    return {
        "atr_14": 5.0,
        "rsi_14": 64.0,
        "macd_histogram": 1.2,
        "adx_14": 31.0,
        "volume_surge": True,
        "vix": 18.0,
    }


def bearish_features() -> dict[str, object]:
    return {
        "atr_14": 5.0,
        "rsi_14": 38.0,
        "macd_histogram": -1.3,
        "adx_14": 29.0,
        "volume_surge": True,
        "vix": 18.0,
    }


def make_trending_bar_rows(
    ticker: str,
    *,
    instrument_id: int = 1,
    count: int = 260,
    start_price: float = 100.0,
    step: float = 0.3,
    volume: int = 1_000_000,
) -> list[dict]:
    start = datetime.now(UTC) - timedelta(days=count)
    rows: list[dict] = []
    for index in range(count):
        close = start_price + (index * step)
        rows.append(
            {
                "instrument_id": instrument_id,
                "ticker": ticker,
                "bar_time": start + timedelta(days=index),
                "open": close - 0.7,
                "high": close + 0.8,
                "low": close - 1.0,
                "close": close,
                "volume": volume,
            }
        )
    rows.reverse()
    return rows


def make_put_continuation_bar_rows(
    ticker: str,
    *,
    instrument_id: int = 1,
    base_close: float = 100.0,
) -> list[dict]:
    count = 260
    start = datetime.now(UTC) - timedelta(days=count)
    rows: list[dict] = []
    for index in range(count):
        close = base_close
        if index == count - 8:
            close = 94.0
        elif index >= count - 4:
            close = 96.0
        low = close - 0.5
        if index == count - 8:
            low = 93.5
        rows.append(
            {
                "instrument_id": instrument_id,
                "ticker": ticker,
                "bar_time": start + timedelta(days=index),
                "open": close + 0.3,
                "high": close + 0.8,
                "low": low,
                "close": close,
                "volume": 1_000_000,
            }
        )
    rows.reverse()
    return rows


def make_stage2_breakout_bar_rows(
    ticker: str,
    *,
    instrument_id: int = 1,
) -> list[dict]:
    start = datetime.now(UTC) - timedelta(days=260)
    closes: list[float] = []
    close = 100.0
    for index in range(260):
        if index < 210:
            close += 0.22
        elif index < 240:
            close += 0.10
        elif index < 255:
            close += 0.35
        else:
            close += 0.90
        closes.append(round(close, 2))

    rows: list[dict] = []
    for index, close in enumerate(closes):
        volume = 1_000_000 if index < 255 else (1_600_000 if index < 259 else 2_600_000)
        rows.append(
            {
                "instrument_id": instrument_id,
                "ticker": ticker,
                "bar_time": start + timedelta(days=index),
                "open": close - 0.6,
                "high": close + 0.7,
                "low": close - 0.9,
                "close": close,
                "volume": volume,
            }
        )
    rows.reverse()
    return rows


def make_stage4_breakdown_bar_rows(
    ticker: str,
    *,
    instrument_id: int = 1,
) -> list[dict]:
    start = datetime.now(UTC) - timedelta(days=260)
    closes: list[float] = []
    close = 240.0
    for index in range(260):
        if index < 210:
            close -= 0.30
        elif index < 240:
            close -= 0.12
        elif index < 255:
            close -= 0.45
        else:
            close -= 1.00
        closes.append(round(close, 2))

    rows: list[dict] = []
    for index, close in enumerate(closes):
        volume = 1_000_000 if index < 255 else (1_700_000 if index < 259 else 2_800_000)
        rows.append(
            {
                "instrument_id": instrument_id,
                "ticker": ticker,
                "bar_time": start + timedelta(days=index),
                "open": close + 0.6,
                "high": close + 0.9,
                "low": close - 0.7,
                "close": close,
                "volume": volume,
            }
        )
    rows.reverse()
    return rows


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    original_macro_momentum = settings.macro_momentum.enabled
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    settings.macro_momentum.enabled = False
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode
        settings.macro_momentum.enabled = original_macro_momentum


async def run_scan_cycle_scenario(config: ScenarioConfig) -> ScenarioRunResult:
    import engine.scan_cycle as sc
    import scripts.run_paper as run_paper
    import strategy.minervini_filter as minervini_filter
    from risk.drawdown_tracker import drawdown_tracker
    from risk.kill_switch import kill_switch
    from risk.pdt_counter import pdt_counter
    from risk.portfolio_risk import portfolio_risk
    from strategy.regime_classifier import regime_classifier
    from strategy.signal_gate import signal_gate

    ticker_configs = {ticker.ticker: ticker for ticker in config.tickers}
    instrument_map = {
        ticker.ticker: {
            "instrument_id": index,
            "ticker": ticker.ticker,
            "gics_sector": ticker.gics_sector,
            "beta_to_spy": ticker.beta_to_spy,
        }
        for index, ticker in enumerate(config.tickers, start=1)
    }
    bar_rows_by_ticker = {
        ticker.ticker: (
            ticker.bars_rows
            if ticker.bars_rows is not None
            else make_trending_bar_rows(
                ticker.ticker, instrument_id=instrument_map[ticker.ticker]["instrument_id"]
            )
        )
        for ticker in config.tickers
    }

    traces = {ticker: ScenarioTickerTrace() for ticker in ticker_configs}
    allocations: list[object] = []
    finish_cycle = AsyncMock()
    send_summary = AsyncMock()
    execution_counter = 0

    zero_snapshot = PortfolioGreekSnapshot()
    original_regime = regime_classifier._current_regime
    original_features = sc.compute_technical_features
    original_stage2_func = sc.check_stage2
    original_stage4_func = sc.check_stage4
    original_gate = signal_gate.evaluate
    original_freshness = sc._passes_freshness_gate
    original_whale_evaluate = sc.whale_engine.evaluate_signal
    original_construct = sc.portfolio_constructor.construct
    original_portfolio_check = portfolio_risk.check_new_entry
    policy_override = config.options_policy_override
    if policy_override is None:
        policy_override = resolve_options_policy(mode="aggressive", settings_obj=settings)

    async def fetch_live_option_quote(signal, snapshot_price: float):
        ticker_cfg = ticker_configs[signal.ticker]
        if ticker_cfg.option_quote is not None:
            return ticker_cfg.option_quote
        return make_option_quote(
            ticker=signal.ticker,
            instrument_id=signal.instrument_id,
            option_type=signal.option_type,
            snapshot_time=config.now_et.astimezone(UTC),
            underlying_price=snapshot_price,
        )

    async def enrich_candidate(ticker: str, price: float):
        ticker_cfg = ticker_configs[ticker]
        enrichment = {
            "price": price,
            "analyst_consensus": {},
            "news_headlines": [],
            "sentiment_score": 0.0,
            "earnings_calendar": [],
        }
        enrichment.update(ticker_cfg.enrichment)
        traces[ticker].enrichment = enrichment
        return enrichment

    def _stage2_side_effect(bars: list[Bar]):
        ticker = bars[0].ticker
        ticker_cfg = ticker_configs[ticker]
        if ticker_cfg.use_real_stage_checks:
            return original_stage2_func(bars)
        return ticker_cfg.stage2_pass, ([] if ticker_cfg.stage2_pass else ["stage2_blocked"])

    def _stage4_side_effect(bars: list[Bar]):
        ticker = bars[0].ticker
        ticker_cfg = ticker_configs[ticker]
        if ticker_cfg.use_real_stage_checks:
            return original_stage4_func(bars)
        return ticker_cfg.stage4_pass, ([] if ticker_cfg.stage4_pass else ["stage4_blocked"])

    def _feature_side_effect(bars: list[Bar]):
        ticker = bars[0].ticker
        ticker_cfg = ticker_configs.get(ticker)
        if ticker_cfg is not None and ticker_cfg.use_real_features:
            return original_features(bars)
        if ticker_cfg is not None and ticker_cfg.features:
            return dict(ticker_cfg.features)
        return dict(bullish_features())

    async def _load_bars_side_effect(instrument_id: int, ticker: str | None = None):
        assert ticker is not None
        return bar_rows_by_ticker[ticker]

    def _freshness_side_effect(
        ticker: str,
        option_type,
        bars,
        snap,
        now_et,
        **kwargs,
    ):
        ticker_cfg = ticker_configs[ticker]
        if ticker_cfg.freshness_override is not None:
            passed, reason, meta = ticker_cfg.freshness_override
        else:
            passed, reason, meta = original_freshness(
                ticker, option_type, bars, snap, now_et=now_et, **kwargs
            )
        traces[ticker].freshness_passed = passed
        traces[ticker].freshness_reason = reason
        traces[ticker].freshness_meta = dict(meta)
        return passed, reason, meta

    async def _gate_side_effect(signal, bars, risk_state, open_positions, **kwargs):
        ticker = signal.ticker
        traces[ticker].signal = signal
        traces[ticker].gate_candidate_option_exposure = kwargs.get("candidate_option_exposure")
        traces[ticker].open_reversal_count_at_gate = sum(
            1 for position in open_positions if getattr(position, "is_reversal_trade", False)
        )
        result = await original_gate(
            signal,
            bars,
            risk_state,
            open_positions,
            **kwargs,
        )
        traces[ticker].gate_result = result
        if not result.passed and result.checks_failed:
            traces[ticker].final_stage = "signal_gate"
            traces[ticker].final_rejection_reason = str(result.checks_failed[0])
        return result

    async def _ai_side_effect(*, ticker: str, trade_context: dict, **kwargs):
        traces[ticker].ai_trade_context = dict(trade_context)
        verdict = ticker_configs[ticker].ai_verdict or make_ai_verdict()
        traces[ticker].ai_verdict = verdict
        return verdict

    async def _macro_side_effect(_regime, _vix, ticker: str):
        result = ticker_configs[ticker].macro_result or make_macro_result()
        traces[ticker].macro_result = result
        if not result.allowed:
            traces[ticker].macro_block_reason = str(result.reason or "")
            traces[ticker].final_stage = "macro_filter"
            traces[ticker].final_rejection_reason = traces[ticker].macro_block_reason
        return result

    def _whale_side_effect(signal, enrichment):
        result = original_whale_evaluate(signal, enrichment)
        traces[signal.ticker].whale_result = result
        if not result.allow:
            traces[signal.ticker].final_stage = "whale_filter"
            traces[signal.ticker].final_rejection_reason = str(result.reason or "")
        return result

    async def _construct_side_effect(
        approved_signals, risk_state, account_value, max_risk_pct=None
    ):
        nonlocal allocations
        allocations = await original_construct(
            approved_signals,
            risk_state,
            account_value,
            max_risk_pct=max_risk_pct,
        )
        for allocation in allocations:
            traces[allocation.ticker].allocated = True
        return allocations

    def _late_contract_check(signal, option_quote) -> tuple[bool, str]:
        if option_quote is None:
            return False, "quote unusable: missing option quote"

        bid = float(getattr(option_quote, "bid", 0.0) or 0.0)
        ask = float(getattr(option_quote, "ask", 0.0) or 0.0)
        mid = float(getattr(option_quote, "mid", 0.0) or 0.0)
        if bid <= 0.0 or ask <= 0.0 or ask < bid or mid <= 0.0:
            return False, "quote unusable: invalid bid/ask"

        target_delta, min_dte, max_dte, _preferred_min, _preferred_max = (
            run_paper._resolve_signal_option_window(signal)
        )
        spread_pct = float(getattr(option_quote, "spread_pct", 0.0) or 0.0)
        spread_abs = ask - bid
        effective_max_spread_abs = max(
            float(policy_override.max_spread_abs_floor),
            mid * float(policy_override.max_spread_abs_mid_multiplier),
        )
        if (
            spread_pct > float(policy_override.max_spread_pct)
            or spread_abs > effective_max_spread_abs
        ):
            return (
                False,
                (
                    f"wide spread: {spread_pct:.1%} / ${spread_abs:.2f} exceeds "
                    f"{policy_override.max_spread_pct:.1%} / ${effective_max_spread_abs:.2f}"
                ),
            )

        open_interest = int(getattr(option_quote, "open_interest", 0) or 0)
        if open_interest < int(policy_override.min_open_interest):
            return (
                False,
                f"open interest too low: {open_interest} < {policy_override.min_open_interest}",
            )

        volume = int(getattr(option_quote, "volume", 0) or 0)
        if volume < int(policy_override.min_daily_volume):
            return (
                False,
                f"option volume too low: {volume} < {policy_override.min_daily_volume}",
            )

        abs_delta = abs(float(getattr(option_quote, "delta", 0.0) or 0.0))
        if abs_delta < float(policy_override.delta_min) or abs_delta > float(
            policy_override.delta_max
        ):
            return (
                False,
                (
                    f"delta out of range: {abs_delta:.2f} not in "
                    f"[{policy_override.delta_min:.2f}, {policy_override.delta_max:.2f}] "
                    f"(target {target_delta:.2f})"
                ),
            )

        dte = int(getattr(option_quote, "dte", 0) or 0)
        if dte < min_dte or dte > max_dte:
            return False, f"DTE out of range: {dte} not in [{min_dte}, {max_dte}]"

        return True, "contract ok"

    async def _pre_execute_side_effect(signal, option_quote):
        ticker = signal.ticker
        ticker_cfg = ticker_configs[ticker]
        if ticker_cfg.use_real_late_contract_check:
            allowed, reason = _late_contract_check(signal, option_quote)
        else:
            allowed, reason = True, ""
        traces[ticker].pre_execute_allowed = allowed
        traces[ticker].pre_execute_reason = reason
        if not allowed:
            traces[ticker].final_stage = "pre_execute_hook"
            traces[ticker].final_rejection_reason = str(reason)
        return allowed, reason

    async def _execute_side_effect(intent):
        nonlocal execution_counter
        execution_counter += 1
        ticker = intent.signal.ticker
        fill_price = (
            float(getattr(intent.option_quote, "ask", 0.0) or 0.0)
            if intent.option_quote is not None
            else float(intent.current_price or 0.0)
        )
        result = SimpleNamespace(
            success=True,
            trade_id=10_000 + execution_counter,
            contracts=int(intent.quantity),
            fill_price=fill_price,
            action_taken="simulated_fill",
            reason="",
        )
        traces[ticker].executed = True
        traces[ticker].execution_result = result
        traces[ticker].final_stage = "executed"
        return result

    async def _build_risk_state():
        return RiskState(
            account_value=config.risk_state.account_value,
            account_peak=config.risk_state.account_peak,
            drawdown_pct=config.risk_state.drawdown_pct,
            daily_realized_pnl=config.risk_state.daily_realized_pnl,
            daily_unrealized_pnl=config.risk_state.daily_unrealized_pnl,
            kill_switch_pnl=config.risk_state.kill_switch_pnl,
            day_trade_count=config.risk_state.day_trade_count,
            streak_count=config.risk_state.streak_count,
            protect_mode=config.risk_state.protect_mode,
            swing_only_mode=config.risk_state.swing_only_mode,
            open_positions=config.risk_state.open_positions,
            portfolio_beta=config.risk_state.portfolio_beta,
            sector_exposure=dict(config.risk_state.sector_exposure),
        )

    async def _fetch_side_effect(query: str, *args):
        normalized = " ".join(query.split())
        if normalized == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": ticker} for ticker in config.db_watchlist_tickers]
        if normalized == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return list(instrument_map.values())
        if "FROM trades t JOIN instruments i ON i.instrument_id = t.instrument_id" in normalized:
            requested = set(args[0])
            return [
                {"ticker": ticker}
                for ticker in sorted(requested & set(config.open_reversal_tickers))
            ]
        raise AssertionError(f"Unexpected query: {query}")

    async def _fetchrow_side_effect(query: str, *args):
        normalized = " ".join(query.split())
        if normalized == "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'":
            return None
        raise AssertionError(f"Unexpected query: {query}")

    def _portfolio_check_side_effect(*args, **kwargs):
        ticker = str(kwargs.get("ticker") or (args[0] if args else ""))
        ticker_cfg = ticker_configs[ticker]
        if ticker_cfg.portfolio_check_result is not None:
            return ticker_cfg.portfolio_check_result
        if ticker_cfg.use_real_portfolio_check:
            return original_portfolio_check(*args, **kwargs)
        return check_new_entry_result

    check_new_entry_result = PortfolioCheckResult(
        allowed=True,
        reason="ok",
        portfolio_greek_snapshot=zero_snapshot,
        post_trade_portfolio_greek_snapshot=zero_snapshot,
    )
    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()
    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(side_effect=enrich_candidate),
        build_risk_state=AsyncMock(side_effect=_build_risk_state),
        fetch_live_option_quote=AsyncMock(side_effect=fetch_live_option_quote),
        logger=logger,
        et=UTC,
        allow_execution=config.allow_execution,
        pre_execute_signal=AsyncMock(side_effect=_pre_execute_side_effect),
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            fixed_now = config.now_et
            stack.enter_context(patch.object(sc.market_clock, "now_et", return_value=fixed_now))
            stack.enter_context(
                patch("strategy.signal_gate.market_clock.now_et", return_value=fixed_now)
            )
            stack.enter_context(
                patch.object(
                    sc.unusual_whales,
                    "get_usage_snapshot",
                    return_value={
                        "total_calls": 0,
                        "successful_calls": 0,
                        "failed_calls": 0,
                        "by_bucket": {},
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": [ticker.ticker for ticker in config.tickers],
                            "source_bucket_counts": {"scenario": len(config.tickers)},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(
                        return_value=[
                            {
                                "ticker": ticker.ticker,
                                "last": ticker.snapshot_price,
                                "volume": ticker.snapshot_volume,
                            }
                            for ticker in config.tickers
                        ]
                    ),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=_fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=_fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_prepare_priced_tickers_for_scan",
                    AsyncMock(
                        return_value=(
                            instrument_map,
                            {
                                "instrument_created": 0,
                                "backfill_requested": 0,
                                "backfilled_tickers": 0,
                                "backfilled_bars": 0,
                                "backfill_errors": 0,
                                "backfill_deferred": 0,
                            },
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc, "_load_local_daily_bars", AsyncMock(side_effect=_load_bars_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
            )
            stack.enter_context(
                patch.object(sc, "compute_technical_features", side_effect=_feature_side_effect)
            )
            stack.enter_context(patch.object(sc, "check_stage2", side_effect=_stage2_side_effect))
            stack.enter_context(patch.object(sc, "check_stage4", side_effect=_stage4_side_effect))
            stack.enter_context(
                patch.object(minervini_filter, "check_stage2", side_effect=_stage2_side_effect)
            )
            stack.enter_context(
                patch.object(minervini_filter, "check_stage4", side_effect=_stage4_side_effect)
            )
            stack.enter_context(
                patch.object(sc, "_passes_freshness_gate", side_effect=_freshness_side_effect)
            )
            stack.enter_context(
                patch.object(
                    sc.DirectionEngine,
                    "assess",
                    AsyncMock(
                        return_value=(
                            config.direction_decision
                            if config.direction_decision is not None
                            else make_direction_decision(bias=MarketBias.NEUTRAL)
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "should_run_trade_alerts",
                    return_value=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "should_run_index_volume_alerts",
                    return_value=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "should_run_reversal_confirmation",
                    return_value=config.enable_reversal_confirmation,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "assess_reversal",
                    AsyncMock(return_value=config.reversal_whale_result),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "reversal_telemetry_enabled",
                    return_value=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "should_run_filter",
                    return_value=config.enable_whale_filter,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.whale_engine,
                    "evaluate_signal",
                    side_effect=_whale_side_effect,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_positions",
                    AsyncMock(return_value=list(config.live_positions)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=config.account_equity)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_build_option_exposure_portfolio_positions",
                    AsyncMock(side_effect=lambda **kwargs: kwargs["base_positions"]),
                )
            )
            stack.enter_context(
                patch.object(signal_gate, "evaluate", AsyncMock(side_effect=_gate_side_effect))
            )
            stack.enter_context(
                patch.object(sc.ai_verdict, "evaluate", AsyncMock(side_effect=_ai_side_effect))
            )
            stack.enter_context(
                patch.object(sc.macro_filter, "check", AsyncMock(side_effect=_macro_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(side_effect=_construct_side_effect),
                )
            )
            stack.enter_context(
                patch.object(sc, "_resolve_active_options_policy", return_value=policy_override)
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=1001))
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "finish_scan_cycle", finish_cycle)
            )
            stack.enter_context(
                patch.object(sc.telegram_alerter, "send_scan_summary", send_summary)
            )
            stack.enter_context(
                patch.object(sc.telegram_alerter, "send_message", AsyncMock(return_value=False))
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(
                patch.object(
                    sc.execution_service, "execute", AsyncMock(side_effect=_execute_side_effect)
                )
            )
            stack.enter_context(patch.object(sc.stop_manager, "register_stop", Mock()))
            stack.enter_context(
                patch.object(
                    sc.stop_manager, "get_stop", return_value=SimpleNamespace(atr_stop_price=0.0)
                )
            )
            stack.enter_context(patch.object(sc.pyramid_manager, "start_pyramid", Mock()))
            stack.enter_context(patch.object(portfolio_risk, "open_positions", []))
            stack.enter_context(
                patch.object(
                    portfolio_risk, "check_new_entry", side_effect=_portfolio_check_side_effect
                )
            )
            stack.enter_context(
                patch.object(drawdown_tracker, "can_trade", return_value=(True, "ok"))
            )
            stack.enter_context(patch.object(kill_switch, "triggered", False))
            stack.enter_context(
                patch.object(
                    type(pdt_counter), "caution_mode", new_callable=PropertyMock, return_value=False
                )
            )
            regime_classifier._current_regime = Regime.TRENDING

            await run_full_scan_cycle(deps)
    finally:
        regime_classifier._current_regime = original_regime

    assert finish_cycle.await_count == 1
    scan_summary = finish_cycle.await_args.args[1]
    skipped_reason = finish_cycle.await_args.kwargs.get("skipped_reason")
    for bucket_name, stage_name in (
        ("gate_blocked", "signal_gate"),
        ("ai_rejected", "ai_approval"),
        ("macro_blocked", "macro_filter"),
        ("contract_blocked", "contract_filter"),
    ):
        items = scan_summary.get(bucket_name, [])
        if not isinstance(items, list):
            continue
        for item in items:
            ticker = str(item.get("ticker") or "")
            if ticker and ticker in traces:
                traces[ticker].final_stage = str(item.get("stage") or stage_name)
                traces[ticker].final_rejection_reason = str(item.get("reason") or "")
                if bucket_name == "ai_rejected":
                    traces[ticker].ai_rejection_reason = traces[ticker].final_rejection_reason
                if bucket_name == "macro_blocked":
                    traces[ticker].macro_block_reason = traces[ticker].final_rejection_reason

    for trace in traces.values():
        if trace.signal is None:
            continue
        fingerprint = trace.signal.fingerprint or {}
        htf_aligned = bool(fingerprint.get("htf_bias_aligned", True))
        trace.htf_penalty_applied = not htf_aligned
        trace.htf_penalty_multiplier = (
            float(settings.sizing_cascade.htf_bias_penalty) if not htf_aligned else 1.0
        )

        whale_size_boost_multiplier = float(
            fingerprint.get("whale_size_boost_multiplier", 1.0) or 1.0
        )
        trace.whale_size_boost_multiplier = whale_size_boost_multiplier
        trace.whale_size_boost_applied = whale_size_boost_multiplier > 1.0

        vix_at_entry = float(getattr(trace.signal, "vix_at_entry", 0.0) or 0.0)
        if vix_at_entry >= float(settings.sizing_cascade.vix_high_threshold):
            trace.vix_multiplier = float(settings.sizing_cascade.vix_multiplier_high)
        else:
            trace.vix_multiplier = 1.0
        trace.vix_multiplier_effect_present = trace.vix_multiplier < 1.0

        bars_since_event_raw = fingerprint.get("bars_since_event", -1)
        try:
            bars_since_event = int(bars_since_event_raw)
        except (TypeError, ValueError):
            bars_since_event = -1
        if bars_since_event == 0:
            trace.confirmation_multiplier = float(settings.sizing_cascade.confirmation_mult_bar0)
        elif bars_since_event == 1:
            trace.confirmation_multiplier = float(settings.sizing_cascade.confirmation_mult_bar1)
        else:
            trace.confirmation_multiplier = 1.0
        trace.confirmation_multiplier_effect_present = trace.confirmation_multiplier < 1.0

    return ScenarioRunResult(
        config=config,
        scan_summary=scan_summary,
        skipped_reason=skipped_reason,
        traces=traces,
        allocations=allocations,
        sent_scan_summary=send_summary.await_count == 1,
    )
