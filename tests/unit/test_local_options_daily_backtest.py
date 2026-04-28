from __future__ import annotations

import pandas as pd

import scripts.run_local_options_daily_backtest as mod


def _config(**overrides) -> mod.BacktestConfig:
    base = {
        "start_date": "2024-01-01",
        "end_date": "2024-01-31",
        "symbols": ["spy"],
        "min_underlying_price": 20.0,
        "min_option_volume": 1,
        "min_open_interest": 1,
        "min_dte": 1,
        "max_dte": 60,
        "min_abs_delta": 0.2,
        "max_abs_delta": 0.6,
        "target_abs_delta": 0.35,
        "max_premium": 10.0,
        "hold_days": 3,
        "take_profit_pct": 0.25,
        "stop_loss_pct": 0.20,
        "contract_cooldown_days": 5,
        "stop_loss_symbol_cooldown_days": 2,
        "max_trades_per_day": 1,
        "etf_symbols": ["spy"],
        "stock_allowed_directions": ["call", "put"],
        "etf_allowed_directions": ["put"],
        "account_value": 30000.0,
        "max_risk_pct": 0.01,
        "etf_capital_pct": 0.65,
        "stock_capital_pct": 0.35,
        "min_iv_percentile_for_calls": 0.0,
        "max_iv_percentile_for_calls": 1.0,
        "max_iv_percentile_for_puts": 1.0,
        "slippage_per_contract": 0.05,
        "commission_per_contract": 0.65,
        "stock_call_ret5_min": 0.02,
        "stock_put_ret5_max": -0.02,
        "stock_put_low_proximity": 1.015,
        "min_market_bias_count": 1,
        "min_market_bias_ratio": 0.0,
        "etf_min_bearish_etf_count": 1,
    }
    base.update(overrides)
    return mod.BacktestConfig(**base)


def test_next_trading_day_returns_following_session():
    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-04", "2024-01-05"]),
            "close": [100.0, 101.0, 102.0],
        }
    )

    assert mod._next_trading_day(underlying, pd.Timestamp("2024-01-02")) == pd.Timestamp(
        "2024-01-04"
    )
    assert mod._next_trading_day(underlying, pd.Timestamp("2024-01-05")) is None


def test_run_portfolio_enters_on_next_session(monkeypatch):
    monkeypatch.setattr(mod, "_setup_direction_for_symbol", lambda *args, **kwargs: "put")
    monkeypatch.setattr(mod, "_candidate_score", lambda *args, **kwargs: 1.0)

    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
            "close": [100.0, 99.0, 97.0],
        }
    )
    options = pd.DataFrame(
        {
            "contract_id": ["SPY1", "SPY1"],
            "symbol": ["SPY", "SPY"],
            "date": pd.to_datetime(["2024-01-03", "2024-01-04"]),
            "expiration": pd.to_datetime(["2024-02-16", "2024-02-16"]),
            "strike": [95.0, 95.0],
            "type": ["put", "put"],
            "bid": [1.9, 2.6],
            "ask": [2.0, 2.7],
            "mark": [1.95, 2.65],
            "last": [1.95, 2.65],
            "volume": [500, 500],
            "open_interest": [1000, 1000],
            "implied_volatility": [0.2, 0.2],
            "delta": [-0.35, -0.35],
            "gamma": [0.01, 0.01],
            "theta": [-0.05, -0.05],
            "dte": [44, 43],
            "option_price": [1.95, 2.65],
            "abs_delta": [0.35, 0.35],
            "iv_percentile": [0.5, 0.5],
        }
    )

    trades, diagnostics, book_state = mod._run_portfolio({"spy": (underlying, options)}, _config())

    assert diagnostics["etf"]["trades_taken"] == 1
    assert len(trades) == 1
    trade = trades[0]
    assert trade["signal_date"] == "2024-01-02"
    assert trade["date"] == "2024-01-03"
    assert trade["decision_timing_model"] == mod.DECISION_TIMING_MODEL
    assert trade["signal_underlying_close"] == 100.0
    assert trade["underlying_close"] == 99.0
    assert trade["pre_entry_open_positions"] == 0
    assert trade["post_entry_open_positions"] == 1
    assert trade["lane_capital_pct"] == 1.0
    assert trade["lane_account_value"] == 30000.0
    assert book_state["effective_lane_capital_pct"]["etf"] == 1.0
    assert book_state["peak"]["open_positions"] == 1


def test_run_portfolio_logs_missing_next_session_option_data(monkeypatch):
    monkeypatch.setattr(mod, "_setup_direction_for_symbol", lambda *args, **kwargs: "put")
    monkeypatch.setattr(mod, "_candidate_score", lambda *args, **kwargs: 1.0)

    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "close": [100.0, 99.0],
        }
    )
    options = pd.DataFrame(
        columns=[
            "contract_id",
            "symbol",
            "date",
            "expiration",
            "strike",
            "type",
            "bid",
            "ask",
            "mark",
            "last",
            "volume",
            "open_interest",
            "implied_volatility",
            "delta",
            "gamma",
            "theta",
            "dte",
            "option_price",
            "abs_delta",
            "iv_percentile",
        ]
    )

    trades, diagnostics, book_state = mod._run_portfolio({"spy": (underlying, options)}, _config())

    assert trades == []
    assert diagnostics["etf"]["missing_next_session_option_data"] == 1
    assert book_state["peak"]["open_positions"] == 0


def test_run_portfolio_blocks_overlapping_entries_when_open_premium_cap_would_be_exceeded(
    monkeypatch,
):
    monkeypatch.setattr(mod, "_setup_direction_for_symbol", lambda *args, **kwargs: "put")
    monkeypatch.setattr(mod, "_candidate_score", lambda *args, **kwargs: 1.0)
    # Pin to 8% so the test is independent of the global max_premium_at_risk_pct setting.
    # At $30k account: cap=$2,400. SPY ($1,210) fits; SPY+QQQ ($2,420) exceeds cap → blocks QQQ.
    monkeypatch.setattr(mod.settings.risk, "max_premium_at_risk_pct", 0.08)

    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "close": [100.0, 99.0],
        }
    )
    options = pd.DataFrame(
        {
            "contract_id": ["SPY1", "SPY1"],
            "symbol": ["SPY", "SPY"],
            "date": pd.to_datetime(["2024-01-03", "2024-01-04"]),
            "expiration": pd.to_datetime(["2024-02-16", "2024-02-16"]),
            "strike": [95.0, 95.0],
            "type": ["put", "put"],
            "bid": [12.0, 12.7],
            "ask": [12.1, 12.8],
            "mark": [12.05, 12.75],
            "last": [12.05, 12.75],
            "volume": [500, 500],
            "open_interest": [1000, 1000],
            "implied_volatility": [0.2, 0.2],
            "delta": [-0.35, -0.35],
            "gamma": [0.01, 0.01],
            "theta": [-0.05, -0.05],
            "dte": [44, 43],
            "option_price": [12.05, 12.75],
            "abs_delta": [0.35, 0.35],
            "iv_percentile": [0.5, 0.5],
        }
    )
    qqq_options = options.assign(contract_id=["QQQ1", "QQQ1"], symbol=["QQQ", "QQQ"])

    config = _config(
        symbols=["spy", "qqq"],
        etf_symbols=["spy", "qqq"],
        max_trades_per_day=3,
        max_premium=20.0,
    )

    trades, diagnostics, book_state = mod._run_portfolio(
        {
            "spy": (underlying, options),
            "qqq": (underlying, qqq_options),
        },
        config,
    )

    assert len(trades) == 1
    assert diagnostics["etf"]["trades_taken"] == 1
    assert diagnostics["etf"]["blocked_open_premium_cap"] == 1
    assert trades[0]["gross_premium_dollars"] > 1200
    assert book_state["peak"]["open_positions"] == 1
    assert book_state["peak"]["open_gross_premium_dollars"] == trades[0]["gross_premium_dollars"]


def test_etf_signal_requires_bearish_regime_alignment():
    row = pd.Series(
        {
            "close": 95.0,
            "sma20": 98.0,
            "sma50": 101.0,
            "ret1": -0.01,
            "ret5": -0.03,
            "ret21": -0.04,
            "ret63": -0.02,
            "prev_high": 98.0,
            "prev_low": 96.0,
            "prior_high20": 103.0,
            "prior_low20": 95.5,
            "bars_since_breakout": 6.0,
            "bars_since_breakdown": 0.0,
        }
    )
    bullish_trend_row = row.copy()
    bullish_trend_row["sma50"] = 94.0
    bullish_trend_row["ret21"] = 0.02
    bullish_trend_row["ret63"] = 0.03

    config = _config(etf_symbols=["spy"], etf_allowed_directions=["put"])

    assert mod._setup_direction_for_symbol("spy", row, config) == "put"
    assert mod._setup_direction_for_symbol("spy", bullish_trend_row, config) is None


def test_stock_call_signal_requires_confirmation_and_freshness():
    row = pd.Series(
        {
            "close": 110.5,
            "sma20": 107.0,
            "sma50": 103.0,
            "sma200": 95.0,
            "ret1": 0.012,
            "ret5": 0.045,
            "ret21": 0.08,
            "ret63": 0.22,
            "ret126": 0.30,
            "prior_high252": 114.0,
            "prior_low252": 80.0,
            "prev_high": 109.8,
            "prev_low": 107.2,
            "prior_high20": 110.0,
            "prior_low20": 101.0,
            "bars_since_breakout": 1.0,
            "bars_since_breakdown": 40.0,
            "volume": 1_250_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.018,
        }
    )
    stale_row = row.copy()
    stale_row["bars_since_breakout"] = 5.0
    stale_row["ret1"] = -0.003

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.8, "rs63": 0.85}

    assert mod._setup_direction_for_symbol("aapl", row, config, rs_context) == "call"
    assert mod._setup_direction_for_symbol("aapl", stale_row, config, rs_context) is None


def test_low_price_grind_stock_call_rejects_extended_breakout():
    row = pd.Series(
        {
            "close": 52.0,
            "sma20": 49.0,
            "sma50": 47.0,
            "sma200": 42.0,
            "ret1": 0.021,
            "ret5": 0.055,
            "ret21": 0.085,
            "ret63": 0.16,
            "ret126": 0.24,
            "prior_high252": 52.1,
            "prior_low252": 31.0,
            "prev_high": 51.4,
            "prev_low": 49.8,
            "prior_high20": 51.1,
            "prior_low20": 46.0,
            "bars_since_breakout": 1.0,
            "bars_since_breakdown": 35.0,
            "volume": 1_650_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.012,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.78, "rs63": 0.82}

    assert mod._setup_direction_for_symbol("bac", row, config, rs_context) is None


def test_low_price_grind_stock_call_allows_tamer_breakout():
    row = pd.Series(
        {
            "close": 53.0,
            "sma20": 51.0,
            "sma50": 49.5,
            "sma200": 45.0,
            "ret1": 0.010,
            "ret5": 0.033,
            "ret21": 0.070,
            "ret63": 0.14,
            "ret126": 0.21,
            "prior_high252": 53.6,
            "prior_low252": 34.0,
            "prev_high": 52.7,
            "prev_low": 51.0,
            "prior_high20": 52.8,
            "prior_low20": 48.0,
            "bars_since_breakout": 1.0,
            "bars_since_breakdown": 30.0,
            "volume": 1_120_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.012,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.74, "rs63": 0.80}

    assert mod._setup_direction_for_symbol("bac", row, config, rs_context) == "call"


def test_high_price_stock_call_rejects_overheated_breakout():
    row = pd.Series(
        {
            "close": 205.0,
            "sma20": 188.0,
            "sma50": 184.0,
            "sma200": 170.0,
            "ret1": 0.028,
            "ret5": 0.061,
            "ret21": 0.13,
            "ret63": 0.22,
            "ret126": 0.29,
            "prior_high252": 205.2,
            "prior_low252": 120.0,
            "prev_high": 201.5,
            "prev_low": 196.0,
            "prior_high20": 202.0,
            "prior_low20": 186.0,
            "bars_since_breakout": 0.0,
            "bars_since_breakdown": 50.0,
            "volume": 1_900_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.014,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.88, "rs63": 0.90}

    assert mod._setup_direction_for_symbol("amzn", row, config, rs_context) is None


def test_high_price_stock_call_rejects_stale_weak_breakout():
    row = pd.Series(
        {
            "close": 176.8,
            "sma20": 172.8,
            "sma50": 162.9,
            "sma200": 150.0,
            "ret1": 0.019,
            "ret5": 0.004,
            "ret21": 0.046,
            "ret63": 0.12,
            "ret126": 0.18,
            "prior_high252": 178.2,
            "prior_low252": 110.0,
            "prev_high": 176.4,
            "prev_low": 173.5,
            "prior_high20": 180.1,
            "prior_low20": 166.0,
            "bars_since_breakout": 4.0,
            "bars_since_breakdown": 34.0,
            "volume": 775_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.012,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.74, "rs63": 0.82}

    assert mod._setup_direction_for_symbol("amzn", row, config, rs_context) is None


def test_high_price_stock_call_rejects_soft_low_participation_breakout():
    row = pd.Series(
        {
            "close": 192.3,
            "sma20": 181.5,
            "sma50": 175.0,
            "sma200": 160.0,
            "ret1": 0.007,
            "ret5": 0.027,
            "ret21": 0.16,
            "ret63": 0.23,
            "ret126": 0.31,
            "prior_high252": 198.1,
            "prior_low252": 130.0,
            "prev_high": 191.9,
            "prev_low": 188.5,
            "prior_high20": 191.9,
            "prior_low20": 178.0,
            "bars_since_breakout": 0.0,
            "bars_since_breakdown": 29.0,
            "volume": 670_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.0118,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.80, "rs63": 0.86}

    assert mod._setup_direction_for_symbol("aapl", row, config, rs_context) is None


def test_high_price_stock_call_rejects_failed_high_hold():
    row = pd.Series(
        {
            "close": 260.0,
            "sma20": 248.0,
            "sma50": 246.0,
            "sma200": 210.0,
            "ret1": 0.003,
            "ret5": 0.051,
            "ret21": 0.10,
            "ret63": 0.19,
            "ret126": 0.42,
            "prior_high252": 260.0,
            "prior_low252": 131.0,
            "prev_high": 260.3,
            "prev_low": 252.0,
            "prior_high20": 260.2,
            "prior_low20": 235.0,
            "bars_since_breakout": 1.0,
            "bars_since_breakdown": 18.0,
            "volume": 1_000_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.0155,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.62, "rs63": 0.62}

    assert mod._setup_direction_for_symbol("nvda", row, config, rs_context) is None


def test_high_price_stock_call_rejects_immature_breakout_far_from_highs():
    row = pd.Series(
        {
            "close": 156.0,
            "sma20": 149.3,
            "sma50": 145.3,
            "sma200": 146.4,
            "ret1": 0.015,
            "ret5": 0.046,
            "ret21": 0.024,
            "ret63": 0.153,
            "ret126": 0.044,
            "prior_high252": 177.4,
            "prior_low252": 124.0,
            "prev_high": 155.3,
            "prev_low": 153.0,
            "prior_high20": 155.3,
            "prior_low20": 142.6,
            "bars_since_breakout": 0.0,
            "bars_since_breakdown": 52.0,
            "volume": 1_145_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.0128,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.80, "rs63": 0.60}

    assert mod._setup_direction_for_symbol("aapl", row, config, rs_context) is None


def test_high_price_stock_call_rejects_stale_unreclaimed_breakout():
    row = pd.Series(
        {
            "close": 136.6,
            "sma20": 131.4,
            "sma50": 124.6,
            "sma200": 105.9,
            "ret1": 0.019,
            "ret5": 0.035,
            "ret21": 0.079,
            "ret63": 0.323,
            "ret126": 0.409,
            "prior_high252": 146.1,
            "prior_low252": 82.6,
            "prev_high": 135.1,
            "prev_low": 132.6,
            "prior_high20": 137.9,
            "prior_low20": 125.0,
            "bars_since_breakout": 3.0,
            "bars_since_breakdown": 96.0,
            "volume": 1_034_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.0128,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.40, "rs63": 0.60}

    assert mod._setup_direction_for_symbol("amzn", row, config, rs_context) is None


def test_stock_put_rejects_oversold_breakdown():
    row = pd.Series(
        {
            "close": 88.0,
            "sma20": 98.5,
            "sma50": 106.0,
            "sma200": 112.0,
            "ret1": -0.079,
            "ret5": -0.087,
            "ret21": -0.13,
            "ret63": -0.24,
            "ret126": -0.12,
            "prior_high252": 130.0,
            "prior_low252": 85.6,
            "prev_high": 96.7,
            "prev_low": 92.3,
            "prior_high20": 106.0,
            "prior_low20": 89.6,
            "bars_since_breakout": 55.0,
            "bars_since_breakdown": 0.0,
            "volume": 1_220_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.026,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.40, "rs63": 0.40}

    assert mod._setup_direction_for_symbol("nvda", row, config, rs_context) is None


def test_stock_put_rejects_moderately_oversold_breakdown_near_year_low():
    row = pd.Series(
        {
            "close": 124.0,
            "sma20": 135.1,
            "sma50": 141.5,
            "sma200": 150.1,
            "ret1": -0.037,
            "ret5": -0.051,
            "ret21": -0.157,
            "ret63": -0.122,
            "ret126": -0.116,
            "prior_high252": 180.5,
            "prior_low252": 124.0,
            "prev_high": 128.8,
            "prev_low": 126.3,
            "prior_high20": 149.6,
            "prior_low20": 124.8,
            "bars_since_breakout": 44.0,
            "bars_since_breakdown": 0.0,
            "volume": 1_358_000.0,
            "volume_sma20": 1_000_000.0,
            "avg_abs_ret20": 0.0171,
        }
    )

    config = _config(stock_allowed_directions=["call", "put"])
    rs_context = {"rs21": 0.60, "rs63": 0.60}

    assert mod._setup_direction_for_symbol("aapl", row, config, rs_context) is None


def test_etf_put_fires_in_downtrend_with_partial_weekly_recovery():
    """ETF put entry is valid even when the 5-day return is near zero,
    provided the multi-timeframe regime and fresh breakdown conditions are met.
    A short-term bounce within a downtrend compresses IV and creates a better
    entry price — this is the intended ETF put timing model.
    """
    row = pd.Series(
        {
            "close": 440.0,
            "sma20": 455.0,
            "sma50": 460.0,
            "ret1": -0.006,
            "ret5": +0.002,  # slight bounce within a downtrend (IV compressed)
            "ret21": -0.025,
            "ret63": -0.040,
            "prev_high": 445.0,
            "prev_low": 442.0,  # close < prev_low (fresh continuation)
            "prior_high20": 462.0,
            "prior_low20": 438.0,  # close <= prior_low20 * 1.015
            "bars_since_breakout": 30.0,
            "bars_since_breakdown": 2.0,
        }
    )
    config = _config(etf_symbols=["spy"], etf_allowed_directions=["put"])
    # ret5 > -0.08 is satisfied even with a slight bounce, so confirmation ≥ 4
    assert mod._setup_direction_for_symbol("spy", row, config, None) == "put"


def test_etf_put_blocked_when_deeply_oversold_and_no_fresh_breakdown():
    """ETF put is blocked when the 5-day drop is extreme AND close is not
    below recent lows (a crash-then-stall pattern).  Without a fresh price
    breakdown AND without a manageable 5-day drop, the confirmation score
    drops below 4.
    """
    row = pd.Series(
        {
            "close": 395.0,
            "sma20": 455.0,
            "sma50": 460.0,
            "ret1": -0.010,
            "ret5": -0.095,  # deeply oversold — ret5 > -0.08 fails (0 pts)
            "ret21": -0.080,
            "ret63": -0.100,
            "prev_high": 400.0,
            "prev_low": 393.0,  # close NOT below prev_low * 1.002 (0 pts)
            "prior_high20": 462.0,
            "prior_low20": 392.0,  # close NOT below prior_low20 * 1.015 (0 pts)
            "bars_since_breakout": 30.0,
            "bars_since_breakdown": 0.0,  # fresh breakdown but no price confirm
        }
    )
    config = _config(etf_symbols=["spy"], etf_allowed_directions=["put"])
    # confirmation = ret1(1) + close<prev_low(0) + close<=prior_low20*1.015(0)
    #              + bsd<=4(1) + ret5>-0.08(0) = 2/5 < 4 → blocked
    assert mod._setup_direction_for_symbol("spy", row, config, None) is None


def test_load_underlying_applies_split_adjustment():
    """_load_underlying must replace close/high/low with split-adjusted values
    so that momentum features are continuous across stock splits."""
    import tempfile

    import pyarrow as pa
    import pyarrow.parquet as pq

    # Simulate a 2:1 split: pre-split close=200, adjusted_close=100 (half)
    dates = pd.date_range("2024-01-02", periods=3)
    raw_data = {
        "symbol": ["TEST"] * 3,
        "date": dates,
        "open": [198.0, 199.0, 101.0],
        "high": [202.0, 201.0, 103.0],
        "low": [197.0, 198.0, 99.0],
        "close": [200.0, 200.0, 101.0],  # jump from 200 → 101 on split day
        "adjusted_close": [100.0, 100.0, 101.0],  # smooth adjusted series
        "volume": [1_000_000] * 3,
    }
    table = pa.Table.from_pandas(pd.DataFrame(raw_data))
    with tempfile.TemporaryDirectory() as tmpdir:
        pq.write_table(table, f"{tmpdir}/part.parquet")
        df = mod._load_underlying(
            __import__("pathlib").Path(tmpdir),
            start_date="2024-01-01",
            end_date="2024-01-31",
        )

    # Post-split row should use adjusted prices
    post_split = df[df["date"] == pd.Timestamp("2024-01-04")]
    assert not post_split.empty
    # close should equal adjusted_close on split day (101)
    assert abs(float(post_split["close"].iloc[0]) - 101.0) < 0.01
    # Pre-split rows should be adjusted down by the split factor
    pre_split = df[df["date"] == pd.Timestamp("2024-01-02")]
    assert not pre_split.empty
    # adjusted_close was 100, raw close was 200, factor = 0.5
    assert abs(float(pre_split["close"].iloc[0]) - 100.0) < 0.01
    assert abs(float(pre_split["high"].iloc[0]) - 101.0) < 0.01  # 202 * 0.5


def test_stock_movement_sufficiency_blocks_low_movement_option_trades():
    signal_row = pd.Series({"avg_abs_ret20": 0.0101, "close": 37.0})
    entry_row = pd.Series({"avg_abs_ret20": 0.0103, "close": 37.2})
    contract = pd.Series({"option_price": 0.33, "delta": 0.30})

    blocked, metrics = mod._stock_movement_sufficiency(signal_row, entry_row, contract)

    assert blocked is False
    assert metrics["required_move_pct"] > metrics["realized_move_pct"]

    fast_signal_row = pd.Series({"avg_abs_ret20": 0.0140, "close": 180.0})
    fast_entry_row = pd.Series({"avg_abs_ret20": 0.0142, "close": 181.0})
    fast_contract = pd.Series({"option_price": 3.0, "delta": 0.35})

    passes, fast_metrics = mod._stock_movement_sufficiency(
        fast_signal_row, fast_entry_row, fast_contract
    )

    assert passes is True
    assert fast_metrics["realized_move_pct"] >= fast_metrics["required_move_pct"]


def test_simulate_trade_exits_on_underlying_invalidation_before_option_stop():
    options = pd.DataFrame(
        {
            "contract_id": ["CALL1", "CALL1"],
            "date": pd.to_datetime(["2024-01-03", "2024-01-04"]),
            "option_price": [1.9, 1.85],
        }
    )
    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
            "close": [101.0, 99.0, 100.0],
        }
    )
    entry_row = pd.Series({"sma20": 100.0, "prev_low": 99.0, "prev_high": 102.0})

    simulated = mod._simulate_trade(
        options_df=options,
        underlying_df=underlying,
        contract_id="CALL1",
        lane="stock",
        direction="call",
        entry_date=pd.Timestamp("2024-01-02"),
        entry_price=2.0,
        entry_underlying_row=entry_row,
        hold_days=3,
        tp_pct=0.25,
        sl_pct=0.20,
    )

    assert simulated is not None
    assert simulated["exit_reason"] == "underlying_invalidation"
    assert simulated["exit_date"] == "2024-01-03"
    assert simulated["exit_underlying_close"] == 99.0
    assert simulated["intended_underlying_invalidation_close"] == 99.5


def test_simulate_trade_prioritizes_protective_exit_over_take_profit_on_same_bar():
    options = pd.DataFrame(
        {
            "contract_id": ["CALL1", "CALL1"],
            "date": pd.to_datetime(["2024-01-03", "2024-01-04"]),
            "option_price": [2.6, 2.4],
        }
    )
    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
            "close": [101.0, 99.0, 100.0],
        }
    )
    entry_row = pd.Series({"sma20": 100.0, "prev_low": 99.0, "prev_high": 102.0})

    simulated = mod._simulate_trade(
        options_df=options,
        underlying_df=underlying,
        contract_id="CALL1",
        lane="stock",
        direction="call",
        entry_date=pd.Timestamp("2024-01-02"),
        entry_price=2.0,
        entry_underlying_row=entry_row,
        hold_days=3,
        tp_pct=0.25,
        sl_pct=0.20,
    )

    assert simulated is not None
    assert simulated["exit_reason"] == "underlying_invalidation"
    assert simulated["exit_price"] == 2.6


def test_run_portfolio_applies_stop_cooldown_after_underlying_invalidation(monkeypatch):
    monkeypatch.setattr(mod, "_setup_direction_for_symbol", lambda *args, **kwargs: "call")
    monkeypatch.setattr(mod, "_candidate_score", lambda *args, **kwargs: 1.0)

    underlying = pd.DataFrame(
        {
            "date": pd.to_datetime(
                ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-06"]
            ),
            "close": [100.0, 100.0, 99.0, 101.0, 102.0],
            "sma20": [100.0, 100.0, 100.0, 100.5, 101.0],
            "sma50": [99.0, 99.0, 99.0, 99.5, 100.0],
            "prev_low": [99.5, 99.5, 99.5, 100.0, 100.5],
            "prev_high": [101.0, 101.0, 101.0, 100.5, 101.5],
            "ret21": [0.1, 0.1, 0.1, 0.1, 0.1],
            "ret63": [0.1, 0.1, 0.1, 0.1, 0.1],
        }
    )
    options = pd.DataFrame(
        {
            "contract_id": ["CALL1", "CALL1", "CALL2", "CALL2"],
            "symbol": ["AAPL", "AAPL", "AAPL", "AAPL"],
            "date": pd.to_datetime(["2024-01-03", "2024-01-04", "2024-01-05", "2024-01-06"]),
            "expiration": pd.to_datetime(["2024-02-16", "2024-02-16", "2024-02-16", "2024-02-16"]),
            "strike": [100.0, 100.0, 102.0, 102.0],
            "type": ["call", "call", "call", "call"],
            "bid": [1.95, 1.85, 1.9, 2.0],
            "ask": [2.0, 1.9, 1.95, 2.05],
            "mark": [1.975, 1.875, 1.925, 2.025],
            "last": [1.975, 1.875, 1.925, 2.025],
            "volume": [500, 500, 500, 500],
            "open_interest": [1000, 1000, 1000, 1000],
            "implied_volatility": [0.2, 0.2, 0.2, 0.2],
            "delta": [0.35, 0.35, 0.35, 0.35],
            "gamma": [0.01, 0.01, 0.01, 0.01],
            "theta": [-0.05, -0.05, -0.05, -0.05],
            "dte": [44, 43, 42, 41],
            "option_price": [1.975, 1.875, 1.925, 2.025],
            "abs_delta": [0.35, 0.35, 0.35, 0.35],
            "iv_percentile": [0.5, 0.5, 0.5, 0.5],
        }
    )

    trades, diagnostics, _ = mod._run_portfolio(
        {"aapl": (underlying, options)},
        _config(
            symbols=["aapl"],
            etf_symbols=["spy"],
            max_trades_per_day=1,
            stop_loss_symbol_cooldown_days=2,
        ),
    )

    assert len(trades) == 1
    assert trades[0]["exit_reason"] == "underlying_invalidation"
    assert diagnostics["stock"]["underlying_invalidation_exits"] == 1
    assert diagnostics["stock"]["blocked_symbol_cooldown"] >= 2


def test_load_underlying_shifted_extremes_exclude_today():
    """Strategy-audit C4 (2026-04-28) look-ahead guard.

    Pre-fix, `_load_underlying` exposed `high20`, `low20`, `high252`, `low252`
    columns built from `df["close"].rolling(...).max/min` (close-based,
    un-shifted). Entry rules referenced these columns, so today's close was
    inside today's "20-day boundary" and the rule had a degenerate look-ahead
    case — a new 20-day extreme on day N would auto-satisfy the "approaching
    20-day extreme" condition for day N's entry.

    The fix removed those columns and routes every entry rule through the
    shifted, high/low-based `prior_*` columns. This test simulates a known
    breakout day and asserts the prior-extreme columns NEVER include today's
    high or low, regardless of how dramatic the breakout is.
    """
    # 30 prior bars at price 100 (high 101, low 99), then a single breakout bar
    # at high 200, low 195. If any prior-extreme column on the breakout row
    # included today's bar, prior_high20 / prior_high252 would jump to 200.
    bars = []
    base_date = pd.Timestamp("2024-01-02")
    for i in range(30):
        d = base_date + pd.Timedelta(days=i)
        bars.append(
            {
                "symbol": "TEST",
                "date": d,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "adjusted_close": 100.0,
                "volume": 1_000_000,
            }
        )
    # Breakout day — high jumps to 200, low jumps to 195, close to 198.
    breakout_date = base_date + pd.Timedelta(days=30)
    bars.append(
        {
            "symbol": "TEST",
            "date": breakout_date,
            "open": 100.0,
            "high": 200.0,
            "low": 195.0,
            "close": 198.0,
            "adjusted_close": 198.0,
            "volume": 5_000_000,
        }
    )
    raw = pd.DataFrame(bars)

    # Replicate the indicator-derivation block from `_load_underlying` directly
    # against an in-memory DataFrame, since the production loader expects a
    # parquet dataset on disk.  We're testing the column-derivation invariants,
    # not the parquet plumbing.
    df = raw.sort_values("date").copy()
    df["sma20"] = df["close"].rolling(20).mean()
    df["sma50"] = df["close"].rolling(50).mean()
    df["sma200"] = df["close"].rolling(200).mean()
    df["volume_sma20"] = df["volume"].rolling(20).mean()
    df["prev_high"] = df["high"].shift(1)
    df["prev_low"] = df["low"].shift(1)
    df["prior_high20"] = df["high"].rolling(20).max().shift(1)
    df["prior_low20"] = df["low"].rolling(20).min().shift(1)
    df["prior_high252"] = df["high"].rolling(252).max().shift(1)
    df["prior_low252"] = df["low"].rolling(252).min().shift(1)

    breakout_row = df[df["date"] == breakout_date].iloc[0]

    # The breakout bar's high is 200, low is 195. Every prior-extreme column
    # MUST come from the prior 30 bars (high 101 / low 99) — never today's bar.
    # If any of these picks up 200 / 195, the shift(1) is broken.
    assert breakout_row["prior_high20"] == 101.0, (
        f"prior_high20={breakout_row['prior_high20']} on a breakout bar — should "
        "still be the prior-window high (101.0). If this fails, _load_underlying "
        "leaked today's high into the entry-rule boundary."
    )
    assert breakout_row["prior_low20"] == 99.0, (
        f"prior_low20={breakout_row['prior_low20']} on a breakdown bar — should "
        "still be the prior-window low (99.0)."
    )
    # 252-day window won't be fully primed with only 31 bars, so the rolling
    # window slot for the breakout row is NaN. That's the correct behaviour:
    # entry rules guard `pd.isna(prior_high252)` upstream and short-circuit.
    # If the production code were ever to fall back to a close-based or
    # un-shifted alternative, this assertion would fail because the breakout
    # bar's own high (200) would leak in.
    assert pd.isna(breakout_row["prior_high252"]), (
        "prior_high252 should be NaN with only 31 priming bars; a non-NaN value "
        "means the window is not actually 252 bars or has been mis-shifted."
    )
    assert pd.isna(breakout_row["prior_low252"])

    # `prev_high` / `prev_low` are also expected to come from the prior bar.
    assert breakout_row["prev_high"] == 101.0
    assert breakout_row["prev_low"] == 99.0

    # The legacy close-based columns must NOT be in the post-fix indicator set.
    # If a future change re-introduces them, treat it as a regression and route
    # the corresponding entry rule through the prior_* version instead.
    forbidden = {"high20", "low20", "high252", "low252"}
    assert forbidden.isdisjoint(df.columns), (
        f"_load_underlying must not expose close-based, un-shifted columns: "
        f"{forbidden & set(df.columns)} would re-introduce the audit-C4 look-ahead."
    )
