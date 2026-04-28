from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd
import pyarrow.dataset as ds

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from risk.position_sizer import calculate_position_size, max_premium_check

DECISION_TIMING_MODEL = "signal_close_enter_next_session_close"


@dataclass
class BacktestConfig:
    start_date: str
    end_date: str | None
    symbols: list[str]
    min_underlying_price: float
    min_option_volume: int
    min_open_interest: int
    min_dte: int
    max_dte: int
    min_abs_delta: float
    max_abs_delta: float
    target_abs_delta: float
    max_premium: float
    hold_days: int
    take_profit_pct: float
    stop_loss_pct: float
    contract_cooldown_days: int
    stop_loss_symbol_cooldown_days: int
    max_trades_per_day: int
    etf_symbols: list[str]
    stock_allowed_directions: list[str]
    etf_allowed_directions: list[str]
    account_value: float
    max_risk_pct: float
    etf_capital_pct: float
    stock_capital_pct: float
    min_iv_percentile_for_calls: float
    max_iv_percentile_for_calls: float
    max_iv_percentile_for_puts: float
    slippage_per_contract: float
    commission_per_contract: float
    stock_call_ret5_min: float
    stock_put_ret5_max: float
    stock_put_low_proximity: float
    min_market_bias_count: int
    min_market_bias_ratio: float
    etf_min_bearish_etf_count: int


def _option_price(df: pd.DataFrame) -> pd.Series:
    mid = (df["bid"].fillna(0) + df["ask"].fillna(0)) / 2.0
    price = mid.where((df["bid"] > 0) & (df["ask"] > 0), df["mark"])
    price = price.where(price > 0, df["last"])
    return price


def _bars_since_event(events: pd.Series) -> pd.Series:
    days_since: list[int | None] = []
    last_event_index: int | None = None
    for idx, event in enumerate(events.fillna(False).astype(bool).tolist()):
        if event:
            last_event_index = idx
            days_since.append(0)
            continue
        if last_event_index is None:
            days_since.append(None)
            continue
        days_since.append(idx - last_event_index)
    return pd.Series(days_since, index=events.index, dtype="float")


def _load_underlying(path: Path, *, start_date: str, end_date: str | None) -> pd.DataFrame:
    dataset = ds.dataset(str(path), format="parquet")
    lookback_start = pd.Timestamp(start_date) - pd.Timedelta(days=420)
    filt = ds.field("date") >= lookback_start
    if end_date:
        filt = filt & (ds.field("date") <= pd.Timestamp(end_date))
    table = dataset.to_table(
        columns=["symbol", "date", "open", "high", "low", "close", "adjusted_close", "volume"],
        filter=filt,
    )
    df = table.to_pandas()
    if df.empty:
        return df
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df = df.sort_values("date").copy()
    # Apply split-adjustment to all price columns so that momentum and trend
    # features are continuous across stock splits (e.g. NVDA 10:1 in Jun 2024,
    # TSLA 3:1 in Aug 2022, GOOGL 20:1 in Jul 2022).  adjusted_close is anchored
    # to recent prices, so post-split rows are unchanged while pre-split rows are
    # scaled down by the split ratio.  high/low/open are scaled by the same factor.
    if "adjusted_close" in df.columns and df["adjusted_close"].notna().any():
        raw_close = df["close"].where(df["close"] > 0)
        adj_factor = df["adjusted_close"] / raw_close
        adj_factor = adj_factor.fillna(1.0).clip(lower=0.0001)
        df["close"] = df["adjusted_close"]
        df["high"] = (df["high"] * adj_factor).round(6)
        df["low"] = (df["low"] * adj_factor).round(6)
        df["open"] = (df["open"] * adj_factor).round(6)
    df["ret1"] = df["close"].pct_change(1)
    df["abs_ret1"] = df["ret1"].abs()
    df["avg_abs_ret20"] = df["abs_ret1"].rolling(20).mean()
    df["ret5"] = df["close"].pct_change(5)
    df["ret21"] = df["close"].pct_change(21)
    df["ret63"] = df["close"].pct_change(63)
    df["ret126"] = df["close"].pct_change(126)
    df["sma20"] = df["close"].rolling(20).mean()
    df["sma50"] = df["close"].rolling(50).mean()
    df["sma200"] = df["close"].rolling(200).mean()
    df["volume_sma20"] = df["volume"].rolling(20).mean()
    df["prev_high"] = df["high"].shift(1)
    df["prev_low"] = df["low"].shift(1)
    # Strategy-audit C4 (2026-04-28): every 20-day / 252-day high or low used in
    # an entry rule MUST be high/low-based AND shifted by one bar so today's
    # bar is excluded. Previously the file also defined `high20`, `low20`,
    # `high252`, `low252` from `df["close"].rolling(...).max/min` (close-based,
    # un-shifted) and used them in entry rules — that's look-ahead: today's
    # close was inside today's "20-day max of closes" boundary. Those four
    # columns were removed; entry rules now read `prior_*` exclusively.
    df["prior_high20"] = df["high"].rolling(20).max().shift(1)
    df["prior_low20"] = df["low"].rolling(20).min().shift(1)
    df["prior_high252"] = df["high"].rolling(252).max().shift(1)
    df["prior_low252"] = df["low"].rolling(252).min().shift(1)
    df["breakout_event"] = df["prior_high20"].notna() & (df["close"] >= df["prior_high20"])
    df["breakdown_event"] = df["prior_low20"].notna() & (df["close"] <= df["prior_low20"])
    df["bars_since_breakout"] = _bars_since_event(df["breakout_event"])
    df["bars_since_breakdown"] = _bars_since_event(df["breakdown_event"])
    return df


def _load_options(
    path: Path, *, start_date: str, end_date: str | None, hold_days: int
) -> pd.DataFrame:
    cols = [
        "contract_id",
        "symbol",
        "expiration",
        "strike",
        "type",
        "bid",
        "ask",
        "mark",
        "last",
        "volume",
        "open_interest",
        "date",
        "implied_volatility",
        "delta",
        "gamma",
        "theta",
    ]
    dataset = ds.dataset(str(path), format="parquet")
    filt = ds.field("date") >= pd.Timestamp(start_date)
    if end_date:
        filt = filt & (
            ds.field("date") <= (pd.Timestamp(end_date) + pd.Timedelta(days=hold_days + 7))
        )
    table = dataset.to_table(columns=cols, filter=filt)
    df = table.to_pandas()
    if df.empty:
        return df
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["expiration"] = pd.to_datetime(df["expiration"]).dt.normalize()
    df["dte"] = (df["expiration"] - df["date"]).dt.days
    df["option_price"] = _option_price(df)
    df["abs_delta"] = df["delta"].abs()
    chain_iv = (
        df[df["implied_volatility"].notna() & (df["implied_volatility"] > 0)]
        .groupby(["symbol", "type", "date"], as_index=False)["implied_volatility"]
        .median()
        .rename(columns={"implied_volatility": "chain_iv"})
        .sort_values(["symbol", "type", "date"])
    )
    if not chain_iv.empty:
        chain_iv["iv_percentile"] = chain_iv.groupby(["symbol", "type"])["chain_iv"].transform(
            lambda s: s.expanding().apply(lambda x: pd.Series(x).rank(pct=True).iloc[-1], raw=False)
        )
        df = df.merge(
            chain_iv[["symbol", "type", "date", "chain_iv", "iv_percentile"]],
            on=["symbol", "type", "date"],
            how="left",
        )
    return df


def _row_for_date(df: pd.DataFrame, target_date: pd.Timestamp) -> pd.Series | None:
    row_df = df[df["date"] == target_date]
    if row_df.empty:
        return None
    return row_df.iloc[0]


def _next_trading_day(underlying: pd.DataFrame, signal_date: pd.Timestamp) -> pd.Timestamp | None:
    future_dates = underlying.loc[underlying["date"] > signal_date, "date"]
    if future_dates.empty:
        return None
    return pd.Timestamp(future_dates.iloc[0])


def _setup_direction(row: pd.Series) -> str | None:
    if pd.isna(row["sma20"]) or pd.isna(row["sma50"]) or pd.isna(row["ret5"]):
        return None
    close = float(row["close"])
    sma20 = float(row["sma20"])
    sma50 = float(row["sma50"])
    ret5 = float(row["ret5"])
    # Use the shifted, low-based "prior 20-day low" / "prior 20-day high" so
    # the entry decision does not see today's bar. See _load_underlying for
    # the audit-C4 history.
    prior_high20 = float(row["prior_high20"]) if pd.notna(row.get("prior_high20")) else close
    prior_low20 = float(row["prior_low20"]) if pd.notna(row.get("prior_low20")) else close

    if close < sma20 and sma20 < sma50 and ret5 < -0.01 and close <= prior_low20 * 1.03:
        return "put"
    if close > sma20 and sma20 > sma50 and ret5 > 0.01 and close >= prior_high20 * 0.97:
        return "call"
    return None


def _candidate_contracts(
    options_df: pd.DataFrame,
    *,
    symbol: str,
    quote_date: pd.Timestamp,
    option_type: str,
    config: BacktestConfig,
) -> pd.DataFrame:
    df = options_df[
        (options_df["symbol"] == symbol.upper())
        & (options_df["date"] == quote_date)
        & (options_df["type"] == option_type)
        & (options_df["dte"] >= config.min_dte)
        & (options_df["dte"] <= config.max_dte)
        & (options_df["volume"] >= config.min_option_volume)
        & (options_df["open_interest"] >= config.min_open_interest)
        & (options_df["option_price"] > 0)
        & (options_df["option_price"] <= config.max_premium)
        & (options_df["abs_delta"] >= config.min_abs_delta)
        & (options_df["abs_delta"] <= config.max_abs_delta)
    ].copy()

    # Basic sanity for Greeks labels.
    if option_type == "call":
        df = df[df["delta"] >= 0]
        if "iv_percentile" in df.columns:
            df = df[
                (df["iv_percentile"].fillna(0.5) >= config.min_iv_percentile_for_calls)
                & (df["iv_percentile"].fillna(0.5) <= config.max_iv_percentile_for_calls)
            ]
    else:
        df = df[df["delta"] <= 0]
        if "iv_percentile" in df.columns:
            df = df[df["iv_percentile"].fillna(0.5) <= config.max_iv_percentile_for_puts]
    return df


def _pick_contract(candidates: pd.DataFrame) -> pd.Series | None:
    if candidates.empty:
        return None
    ranked = candidates.assign(
        delta_distance=(candidates["abs_delta"] - candidates.attrs["target_abs_delta"]).abs()
    ).sort_values(
        by=["delta_distance", "volume", "open_interest", "option_price"],
        ascending=[True, False, False, True],
    )
    return ranked.iloc[0]


def _candidate_score(row: pd.Series, direction: str) -> float:
    close = float(row["close"])
    sma20 = float(row["sma20"]) if pd.notna(row.get("sma20")) else close
    sma50 = float(row["sma50"]) if pd.notna(row.get("sma50")) else close
    ret1 = float(row["ret1"]) if pd.notna(row.get("ret1")) else 0.0
    ret5 = float(row["ret5"]) if pd.notna(row.get("ret5")) else 0.0
    ret21 = float(row["ret21"]) if pd.notna(row.get("ret21")) else 0.0
    ret63 = float(row["ret63"]) if pd.notna(row.get("ret63")) else 0.0
    prev_high = float(row["prev_high"]) if pd.notna(row.get("prev_high")) else close
    prev_low = float(row["prev_low"]) if pd.notna(row.get("prev_low")) else close
    prior_high20 = float(row["prior_high20"]) if pd.notna(row.get("prior_high20")) else close
    prior_low20 = float(row["prior_low20"]) if pd.notna(row.get("prior_low20")) else close
    volume = float(row["volume"]) if pd.notna(row.get("volume")) else 0.0
    volume_sma20 = float(row["volume_sma20"]) if pd.notna(row.get("volume_sma20")) else 0.0
    volume_ratio = 1.0 if volume_sma20 <= 0 else volume / volume_sma20
    volume_score = min(max(volume_ratio, 0.5), 1.5) / 1.5

    def freshness_score(value: float | None) -> float:
        if value is None or pd.isna(value):
            return 0.0
        days = float(value)
        if days <= 0:
            return 1.0
        if days <= 1:
            return 0.7
        if days <= 2:
            return 0.4
        return 0.0

    if direction == "put":
        trend_score = (
            int(close < sma50) + int(sma20 < sma50) + int(ret21 < 0) + int(ret63 < 0)
        ) / 4.0
        confirmation_score = (
            int(ret1 < 0) + int(close < prev_low) + int(close <= prior_low20 * 1.005)
        ) / 3.0
        freshness = freshness_score(row.get("bars_since_breakdown"))
        extension_penalty = min(max(abs(min(ret5, 0.0)) - 0.08, 0.0) / 0.08, 1.0)
    else:
        trend_score = (
            int(close > sma50) + int(sma20 > sma50) + int(ret21 > 0) + int(ret63 > 0)
        ) / 4.0
        confirmation_score = (
            int(ret1 > 0) + int(close > prev_high * 0.995) + int(close >= prior_high20 * 0.99)
        ) / 3.0
        freshness = freshness_score(row.get("bars_since_breakout"))
        extension_penalty = min(max(max(ret5, 0.0) - 0.10, 0.0) / 0.10, 1.0)
    score = (
        (trend_score * 0.35)
        + (confirmation_score * 0.35)
        + (freshness * 0.20)
        + (volume_score * 0.10)
        - (extension_penalty * 0.25)
    )
    return round(score, 6)


def _allowed_direction(symbol: str, direction: str | None, config: BacktestConfig) -> str | None:
    if direction is None:
        return None
    allowed = (
        config.etf_allowed_directions
        if symbol.lower() in config.etf_symbols
        else config.stock_allowed_directions
    )
    return direction if direction in allowed else None


def _setup_direction_for_symbol(
    symbol: str, row: pd.Series, config: BacktestConfig, rs_context: dict[str, float] | None = None
) -> str | None:
    if symbol.lower() in config.etf_symbols:
        required = [
            "sma20",
            "sma50",
            "ret1",
            "ret5",
            "ret21",
            "ret63",
            "prev_high",
            "prev_low",
            "prior_high20",
            "prior_low20",
            "bars_since_breakout",
            "bars_since_breakdown",
        ]
        if any(pd.isna(row.get(col)) for col in required):
            return None
        close = float(row["close"])
        sma20 = float(row["sma20"])
        sma50 = float(row["sma50"])
        ret1 = float(row["ret1"])
        ret5 = float(row["ret5"])
        ret21 = float(row["ret21"])
        ret63 = float(row["ret63"])
        prev_high = float(row["prev_high"])
        prev_low = float(row["prev_low"])
        prior_high20 = float(row["prior_high20"])
        prior_low20 = float(row["prior_low20"])
        bars_since_breakout = float(row["bars_since_breakout"])
        bars_since_breakdown = float(row["bars_since_breakdown"])

        bearish_regime_score = (
            int(close < sma20)
            + int(close < sma50)
            + int(sma20 < sma50)
            + int(ret21 < -0.002)
            + int(ret63 < 0)
        )
        bearish_confirmation_score = (
            int(ret1 < -0.001)
            + int(close < prev_low * 1.002)
            + int(close <= prior_low20 * 1.015)
            + int(bars_since_breakdown <= 4)
            + int(ret5 > -0.08)
        )
        if (
            bearish_regime_score >= 4
            and bearish_confirmation_score >= 4
            and ret1 < -0.001
            and bars_since_breakdown <= 4
        ):
            return "put"

        bullish_regime_score = (
            int(close > sma20)
            + int(close > sma50)
            + int(sma20 > sma50)
            + int(ret21 > 0.002)
            + int(ret63 > 0)
        )
        bullish_confirmation_score = (
            int(ret1 > 0.001)
            + int(close > prev_high * 0.998)
            + int(close >= prior_high20 * 0.99)
            + int(bars_since_breakout <= 4)
            + int(ret5 < 0.08)
        )
        if (
            bullish_regime_score >= 4
            and bullish_confirmation_score >= 4
            and ret1 > 0.001
            and bars_since_breakout <= 4
        ):
            return "call"
        return None
    required = [
        "sma20",
        "sma50",
        "sma200",
        "ret1",
        "ret5",
        "ret21",
        "ret63",
        "ret126",
        "prior_high252",
        "prior_low252",
        "prior_high20",
        "prior_low20",
        "prev_high",
        "prev_low",
        "bars_since_breakout",
        "bars_since_breakdown",
        "volume_sma20",
        "avg_abs_ret20",
    ]
    if any(pd.isna(row.get(col)) for col in required):
        return None
    close = float(row["close"])
    sma20 = float(row["sma20"])
    sma50 = float(row["sma50"])
    sma200 = float(row["sma200"])
    ret1 = float(row["ret1"])
    ret5 = float(row["ret5"])
    ret21 = float(row["ret21"])
    ret63 = float(row["ret63"])
    ret126 = float(row["ret126"])
    # Audit C4: use the shifted, high/low-based "prior 252-day" extremes so the
    # entry rule does not see today's bar.  Pre-fix this file used `high252` /
    # `low252` (close-based, un-shifted) which trivially included today's close
    # in the rolling-window boundary.
    prior_high252 = float(row["prior_high252"])
    prior_low252 = float(row["prior_low252"])
    prev_high = float(row["prev_high"])
    prev_low = float(row["prev_low"])
    prior_high20 = float(row["prior_high20"])
    prior_low20 = float(row["prior_low20"])
    bars_since_breakout = float(row["bars_since_breakout"])
    bars_since_breakdown = float(row["bars_since_breakdown"])
    volume = float(row["volume"]) if pd.notna(row.get("volume")) else 0.0
    volume_sma20 = float(row["volume_sma20"])
    volume_ratio = 1.0 if volume_sma20 <= 0 else volume / volume_sma20
    avg_abs_ret20 = float(row["avg_abs_ret20"])
    close_vs_sma20 = (close / sma20) - 1.0 if sma20 > 0 else 0.0
    close_vs_sma50 = (close / sma50) - 1.0 if sma50 > 0 else 0.0
    close_vs_sma200 = (close / sma200) - 1.0 if sma200 > 0 else 0.0
    dist_prior_high252 = (close / prior_high252) if prior_high252 > 0 else 0.0
    breakout_gap_prev_high = (close / prev_high) - 1.0 if prev_high > 0 else 0.0
    breakout_gap_high20 = (close / prior_high20) - 1.0 if prior_high20 > 0 else 0.0
    rs63 = 0.5 if rs_context is None else float(rs_context.get("rs63", 0.5))
    rs21 = 0.5 if rs_context is None else float(rs_context.get("rs21", 0.5))

    bullish_score = (
        int(close > sma50)
        + int(sma50 > sma200)
        + int(ret21 > 0)
        + int(ret63 > 0)
        + int(ret126 > 0)
        + int(rs63 >= 0.50)
        + int(rs21 >= 0.50)
        + int(close >= prior_high252 * 0.88)
    )
    bullish_confirmation_score = (
        int(ret1 > 0)
        + int(ret5 >= config.stock_call_ret5_min)
        + int(ret5 <= 0.12)
        + int(close >= sma20 * 0.995)
        + int(close > prev_high * 0.995)
        + int(close >= prior_high20 * 0.975)
        + int(volume_ratio >= 0.80)
        + int(bars_since_breakout <= 4)
    )
    if (
        bullish_score >= 5
        and bullish_confirmation_score >= 6
        and ret1 > 0
        and bars_since_breakout <= 4
    ):
        low_price_grind_call = close < 75 and avg_abs_ret20 < 0.015
        if low_price_grind_call:
            if not (
                ret1 <= 0.015
                and ret5 <= 0.04
                and close_vs_sma20 <= 0.05
                and close_vs_sma50 <= 0.08
                and 0.70 <= volume_ratio <= 1.40
                and dist_prior_high252 <= 0.995
            ):
                return None
        else:
            overheated_high_price_call = (
                close_vs_sma20 > 0.08 and ret1 > 0.02 and dist_prior_high252 >= 0.998
            )
            stale_weak_high_price_call = bars_since_breakout >= 3 and (
                ret5 < 0.01 or volume_ratio < 0.85
            )
            low_conviction_high_price_call = (
                avg_abs_ret20 < 0.010 and ret5 < 0.025 and close_vs_sma20 < 0.04
            )
            immature_high_price_call = (
                close >= 100
                and dist_prior_high252 < 0.90
                and ret126 < 0.08
                and close_vs_sma200 < 0.10
            )
            failed_high_hold_call = (
                dist_prior_high252 >= 0.95
                and bars_since_breakout <= 2
                and breakout_gap_prev_high <= 0
                and breakout_gap_high20 <= 0
                and ret1 < 0.006
            )
            stale_unreclaimed_high_price_call = (
                close >= 100
                and bars_since_breakout >= 3
                and breakout_gap_high20 <= 0
                and volume_ratio < 1.05
            )
            soft_breakout_high_price_call = (
                volume_ratio < 0.75
                and breakout_gap_prev_high < 0.003
                and breakout_gap_high20 < 0.003
            )
            if (
                overheated_high_price_call
                or stale_weak_high_price_call
                or low_conviction_high_price_call
                or immature_high_price_call
                or failed_high_hold_call
                or stale_unreclaimed_high_price_call
                or soft_breakout_high_price_call
            ):
                return None
        return "call"

    bearish_score = (
        int(close < sma50)
        + int(sma50 < sma200)
        + int(ret21 < 0)
        + int(ret63 < 0)
        + int(ret126 < 0)
        + int(rs63 <= 0.50)
        + int(rs21 <= 0.50)
        + int(close <= prior_low252 * 1.12)
    )
    bearish_confirmation_score = (
        int(ret1 < 0)
        + int(ret5 <= config.stock_put_ret5_max)
        + int(ret5 >= -0.12)
        + int(close <= sma20 * 1.005)
        + int(close < prev_low * 1.005)
        + int(close <= prior_low20 * config.stock_put_low_proximity)
        + int(volume_ratio >= 0.80)
        + int(bars_since_breakdown <= 4)
    )
    if (
        bearish_score >= 5
        and bearish_confirmation_score >= 6
        and ret1 < 0
        and bars_since_breakdown <= 4
    ):
        oversold_breakdown_put = (
            bars_since_breakdown <= 1
            and ret1 <= -0.03
            and ret5 <= -0.05
            and close_vs_sma20 <= -0.08
            and (close / prior_low252) <= 1.03
        )
        if oversold_breakdown_put:
            return None
        return "put"
    return None


def _lane_name(symbol: str, config: BacktestConfig) -> str:
    return "etf" if symbol.lower() in config.etf_symbols else "stock"


def _resolve_effective_lane_capital_pct(
    symbol_data: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    config: BacktestConfig,
) -> dict[str, float]:
    configured = {
        "etf": max(0.0, float(config.etf_capital_pct)),
        "stock": max(0.0, float(config.stock_capital_pct)),
    }
    present_lanes = {_lane_name(symbol, config) for symbol in symbol_data}
    if not present_lanes:
        return configured
    total_present = sum(configured[lane] for lane in present_lanes)
    if total_present <= 0:
        equal_weight = round(1.0 / len(present_lanes), 6)
        return {lane: equal_weight for lane in present_lanes}
    return {lane: round(configured[lane] / total_present, 6) for lane in present_lanes}


def _active_positions(open_positions: list[dict], as_of: pd.Timestamp) -> list[dict]:
    return [
        position
        for position in open_positions
        if pd.Timestamp(position["entry_date"]) <= as_of <= pd.Timestamp(position["exit_date"])
    ]


def _book_state(active_positions: list[dict]) -> dict:
    by_lane: dict[str, dict[str, float | int]] = {}
    for position in active_positions:
        lane = str(position["lane"])
        lane_state = by_lane.setdefault(
            lane,
            {
                "open_positions": 0,
                "open_gross_premium_dollars": 0.0,
                "open_risk_dollars": 0.0,
            },
        )
        lane_state["open_positions"] += 1
        lane_state["open_gross_premium_dollars"] += float(position["gross_premium_dollars"])
        lane_state["open_risk_dollars"] += float(position["total_risk_dollars"])

    return {
        "open_positions": sum(int(state["open_positions"]) for state in by_lane.values()),
        "open_gross_premium_dollars": round(
            sum(float(state["open_gross_premium_dollars"]) for state in by_lane.values()),
            2,
        ),
        "open_risk_dollars": round(
            sum(float(state["open_risk_dollars"]) for state in by_lane.values()),
            2,
        ),
        "by_lane": {
            lane: {
                "open_positions": int(state["open_positions"]),
                "open_gross_premium_dollars": round(float(state["open_gross_premium_dollars"]), 2),
                "open_risk_dollars": round(float(state["open_risk_dollars"]), 2),
            }
            for lane, state in by_lane.items()
        },
    }


def _stock_movement_sufficiency(
    signal_row: pd.Series,
    entry_row: pd.Series,
    contract: pd.Series,
) -> tuple[bool, dict[str, float]]:
    underlying_close = max(float(entry_row["close"]), 1e-9)
    abs_delta = max(abs(float(contract["delta"])), 0.2)
    option_price = max(float(contract["option_price"]), 0.01)
    signal_avg_abs_ret20 = (
        float(signal_row.get("avg_abs_ret20")) if pd.notna(signal_row.get("avg_abs_ret20")) else 0.0
    )
    entry_avg_abs_ret20 = (
        float(entry_row.get("avg_abs_ret20")) if pd.notna(entry_row.get("avg_abs_ret20")) else 0.0
    )
    realized_move_pct = max(signal_avg_abs_ret20, entry_avg_abs_ret20)
    premium_load_pct = option_price / underlying_close
    required_move_pct = min(
        0.03,
        max(0.0115, premium_load_pct * (0.25 / abs_delta)),
    )
    metrics = {
        "signal_avg_abs_ret20": round(signal_avg_abs_ret20, 6),
        "entry_avg_abs_ret20": round(entry_avg_abs_ret20, 6),
        "realized_move_pct": round(realized_move_pct, 6),
        "required_move_pct": round(required_move_pct, 6),
        "movement_sufficiency_ratio": round(
            realized_move_pct / required_move_pct,
            6,
        )
        if required_move_pct > 0
        else 0.0,
    }
    return realized_move_pct >= required_move_pct, metrics


def _underlying_invalidation_close(
    lane: str,
    direction: str,
    entry_row: pd.Series,
) -> float | None:
    if lane != "stock":
        return None
    sma20 = entry_row.get("sma20")
    prev_low = entry_row.get("prev_low")
    prev_high = entry_row.get("prev_high")
    if direction == "call":
        levels = [
            float(sma20) * 0.995 if pd.notna(sma20) else None,
            float(prev_low) if pd.notna(prev_low) else None,
        ]
        valid_levels = [level for level in levels if level is not None]
        return round(max(valid_levels), 6) if valid_levels else None
    if direction == "put":
        levels = [
            float(sma20) * 1.005 if pd.notna(sma20) else None,
            float(prev_high) if pd.notna(prev_high) else None,
        ]
        valid_levels = [level for level in levels if level is not None]
        return round(min(valid_levels), 6) if valid_levels else None
    return None


def _empty_peak_book_state() -> dict:
    return {
        "open_positions": 0,
        "open_gross_premium_dollars": 0.0,
        "open_risk_dollars": 0.0,
        "by_lane": {},
    }


def _update_peak_book_state(peak_state: dict, current_state: dict) -> dict:
    updated = {
        "open_positions": max(
            int(peak_state["open_positions"]), int(current_state["open_positions"])
        ),
        "open_gross_premium_dollars": round(
            max(
                float(peak_state["open_gross_premium_dollars"]),
                float(current_state["open_gross_premium_dollars"]),
            ),
            2,
        ),
        "open_risk_dollars": round(
            max(float(peak_state["open_risk_dollars"]), float(current_state["open_risk_dollars"])),
            2,
        ),
        "by_lane": dict(peak_state.get("by_lane", {})),
    }
    for lane, state in current_state.get("by_lane", {}).items():
        previous = updated["by_lane"].get(
            lane,
            {
                "open_positions": 0,
                "open_gross_premium_dollars": 0.0,
                "open_risk_dollars": 0.0,
            },
        )
        updated["by_lane"][lane] = {
            "open_positions": max(int(previous["open_positions"]), int(state["open_positions"])),
            "open_gross_premium_dollars": round(
                max(
                    float(previous["open_gross_premium_dollars"]),
                    float(state["open_gross_premium_dollars"]),
                ),
                2,
            ),
            "open_risk_dollars": round(
                max(float(previous["open_risk_dollars"]), float(state["open_risk_dollars"])),
                2,
            ),
        }
    return updated


def _simulate_trade(
    options_df: pd.DataFrame,
    underlying_df: pd.DataFrame,
    contract_id: str,
    lane: str,
    direction: str,
    entry_date: pd.Timestamp,
    entry_price: float,
    entry_underlying_row: pd.Series,
    hold_days: int,
    tp_pct: float,
    sl_pct: float,
) -> dict | None:
    path = options_df[options_df["contract_id"] == contract_id].sort_values("date")
    future = path[path["date"] > entry_date].head(hold_days)
    if future.empty:
        return None

    target = entry_price * (1.0 + tp_pct)
    stop = entry_price * (1.0 - sl_pct)
    invalidation_underlying_close = _underlying_invalidation_close(
        lane, direction, entry_underlying_row
    )
    future_underlying = (
        underlying_df[underlying_df["date"] > entry_date].head(hold_days).set_index("date")
    )
    exit_row = future.iloc[-1]
    exit_reason = "time_exit"
    exit_underlying_close = None
    for _, row in future.iterrows():
        price = float(row["option_price"])
        trade_date = pd.Timestamp(row["date"])
        underlying_row = (
            future_underlying.loc[trade_date] if trade_date in future_underlying.index else None
        )
        if underlying_row is not None:
            exit_underlying_close = float(underlying_row["close"])
        hit_invalidation = False
        if invalidation_underlying_close is not None and underlying_row is not None:
            if (
                direction == "call"
                and float(underlying_row["close"]) <= invalidation_underlying_close
            ):
                hit_invalidation = True
            if (
                direction == "put"
                and float(underlying_row["close"]) >= invalidation_underlying_close
            ):
                hit_invalidation = True
        hit_stop = price <= stop
        hit_take_profit = price >= target

        # Daily-close backtests cannot know intraday ordering, so use an explicit,
        # conservative precedence: thesis invalidation, then stop, then take profit.
        if hit_invalidation:
            exit_row = row
            exit_reason = "underlying_invalidation"
            break
        if hit_stop:
            exit_row = row
            exit_reason = "stop_loss"
            break
        if hit_take_profit:
            exit_row = row
            exit_reason = "take_profit"
            break

    exit_price = float(exit_row["option_price"])
    exit_trade_date = pd.Timestamp(exit_row["date"])
    if exit_trade_date in future_underlying.index:
        exit_underlying_close = float(future_underlying.loc[exit_trade_date]["close"])
    take_profit_overshoot_pct = 0.0
    stop_overshoot_pct = 0.0
    if exit_reason == "take_profit" and target > 0:
        take_profit_overshoot_pct = max(0.0, ((exit_price - target) / target) * 100)
    if exit_reason == "stop_loss" and stop > 0:
        stop_overshoot_pct = max(0.0, ((stop - exit_price) / stop) * 100)
    return {
        "contract_id": contract_id,
        "exit_date": str(pd.Timestamp(exit_row["date"]).date()),
        "exit_price": round(exit_price, 4),
        "exit_reason": exit_reason,
        "intended_take_profit_price": round(target, 4),
        "intended_stop_price": round(stop, 4),
        "intended_underlying_invalidation_close": invalidation_underlying_close,
        "exit_underlying_close": round(exit_underlying_close, 4)
        if exit_underlying_close is not None
        else None,
        "take_profit_overshoot_pct": round(take_profit_overshoot_pct, 4),
        "stop_overshoot_pct": round(stop_overshoot_pct, 4),
        "pnl_dollars": round((exit_price - entry_price) * 100, 2),
        "pnl_pct": round(((exit_price / entry_price) - 1.0) * 100, 2),
    }


def _load_symbol_data(
    symbol: str, config: BacktestConfig
) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    base = Path("data") / symbol.lower()
    underlying_path = base / "underlying.parquet"
    options_path = base / "options.parquet"
    fallback_underlying_path = Path("data") / f"{symbol.lower()}_underlying.parquet"
    if not options_path.exists():
        return None

    underlying = pd.DataFrame()
    if underlying_path.exists():
        underlying = _load_underlying(
            underlying_path, start_date=config.start_date, end_date=config.end_date
        )
    if underlying.empty and fallback_underlying_path.exists():
        underlying = _load_underlying(
            fallback_underlying_path, start_date=config.start_date, end_date=config.end_date
        )
    options = _load_options(
        options_path,
        start_date=config.start_date,
        end_date=config.end_date,
        hold_days=config.hold_days,
    )
    if underlying.empty or options.empty:
        return None

    start_ts = pd.Timestamp(config.start_date)
    end_ts = pd.Timestamp(config.end_date) if config.end_date else underlying["date"].max()
    underlying = underlying[(underlying["date"] >= start_ts) & (underlying["date"] <= end_ts)]
    if underlying.empty:
        return None
    return underlying, options


def _run_portfolio(
    symbol_data: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    config: BacktestConfig,
) -> tuple[list[dict], dict, dict]:
    all_signal_dates = sorted(
        {
            pd.Timestamp(row["date"])
            for underlying, _ in symbol_data.values()
            for _, row in underlying.iterrows()
        }
    )
    trades: list[dict] = []
    open_positions: list[dict] = []
    symbol_blocked_until: dict[str, pd.Timestamp] = {}
    contract_blocked_until: dict[str, pd.Timestamp] = {}
    diagnostics: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    effective_lane_capital_pct = _resolve_effective_lane_capital_pct(symbol_data, config)
    lane_trade_caps = {
        lane: max(1, int(round(config.max_trades_per_day * lane_pct)))
        for lane, lane_pct in effective_lane_capital_pct.items()
    }
    lane_account_values = {
        lane: round(config.account_value * lane_pct, 2)
        for lane, lane_pct in effective_lane_capital_pct.items()
    }
    lane_open_premium_caps = {
        lane: round(account_value * settings.risk.max_premium_at_risk_pct, 2)
        for lane, account_value in lane_account_values.items()
    }
    lane_open_risk_caps = {
        lane: round(
            lane_account_values[lane] * config.max_risk_pct * lane_trade_caps.get(lane, 1),
            2,
        )
        for lane in lane_account_values
    }
    overall_open_premium_cap = round(
        config.account_value * settings.risk.max_premium_at_risk_pct, 2
    )
    overall_open_risk_cap = round(sum(lane_open_risk_caps.values()), 2)
    peak_book_state = _empty_peak_book_state()

    for signal_date in all_signal_dates:
        daily_rows: dict[str, pd.Series] = {}
        stock_rows: dict[str, pd.Series] = {}
        raw_directions: dict[str, str | None] = {}
        rs_context_by_symbol: dict[str, dict[str, float]] = {}
        stock_candidates_total = 0
        stock_bullish_signals = 0
        stock_bearish_signals = 0
        for symbol, (underlying, _) in symbol_data.items():
            row = _row_for_date(underlying, signal_date)
            if row is None:
                continue
            if float(row["close"]) < config.min_underlying_price:
                continue
            daily_rows[symbol] = row
            if symbol.lower() not in config.etf_symbols:
                stock_rows[symbol] = row
                stock_candidates_total += 1
        if stock_rows:
            rs21 = pd.Series({symbol: float(row["ret21"]) for symbol, row in stock_rows.items()})
            rs63 = pd.Series({symbol: float(row["ret63"]) for symbol, row in stock_rows.items()})
            rs21_rank = rs21.rank(pct=True, method="average").to_dict()
            rs63_rank = rs63.rank(pct=True, method="average").to_dict()
            for symbol in stock_rows:
                rs_context_by_symbol[symbol] = {
                    "rs21": float(rs21_rank.get(symbol, 0.5)),
                    "rs63": float(rs63_rank.get(symbol, 0.5)),
                }
        for symbol, row in daily_rows.items():
            raw_direction = _setup_direction_for_symbol(
                symbol, row, config, rs_context_by_symbol.get(symbol)
            )
            raw_directions[symbol] = raw_direction
            if symbol.lower() not in config.etf_symbols:
                if raw_direction == "call":
                    stock_bullish_signals += 1
                elif raw_direction == "put":
                    stock_bearish_signals += 1
        stock_bullish_breadth = (
            stock_bullish_signals / stock_candidates_total if stock_candidates_total > 0 else 0.0
        )
        stock_bearish_breadth = (
            stock_bearish_signals / stock_candidates_total if stock_candidates_total > 0 else 0.0
        )
        watchlist_above_50 = (
            sum(1 for row in stock_rows.values() if float(row["close"]) > float(row["sma50"]))
            / stock_candidates_total
            if stock_candidates_total > 0
            else 0.0
        )
        median_ret63 = (
            pd.Series([float(row["ret63"]) for row in stock_rows.values()]).median()
            if stock_rows
            else 0.0
        )
        market_bias: str | None = None
        if (
            stock_bullish_signals >= config.min_market_bias_count
            and stock_bullish_breadth >= config.min_market_bias_ratio
            and stock_bullish_signals > stock_bearish_signals
            and watchlist_above_50 >= 0.60
            and median_ret63 > 0.05
        ):
            market_bias = "bullish"
        elif (
            stock_bearish_signals >= config.min_market_bias_count
            and stock_bearish_breadth >= config.min_market_bias_ratio
            and stock_bearish_signals > stock_bullish_signals
            and watchlist_above_50 <= 0.40
            and median_ret63 < -0.05
        ):
            market_bias = "bearish"
        etf_bearish_count = sum(
            1
            for sym, rd in raw_directions.items()
            if sym.lower() in config.etf_symbols and rd == "put"
        )
        daily_candidates: list[dict] = []
        for symbol, (underlying, options) in symbol_data.items():
            lane = _lane_name(symbol, config)
            signal_row = daily_rows.get(symbol)
            if signal_row is None:
                diagnostics[lane]["missing_underlying_row"] += 1
                continue
            if float(signal_row["close"]) < config.min_underlying_price:
                diagnostics[lane]["below_min_underlying_price"] += 1
                continue
            entry_date = _next_trading_day(underlying, signal_date)
            if entry_date is None:
                diagnostics[lane]["no_next_session_underlying"] += 1
                continue
            if entry_date <= symbol_blocked_until.get(symbol, pd.Timestamp.min):
                diagnostics[lane]["blocked_symbol_cooldown"] += 1
                continue
            entry_row = _row_for_date(underlying, entry_date)
            if entry_row is None:
                diagnostics[lane]["missing_next_session_underlying_row"] += 1
                continue
            if float(entry_row["close"]) < config.min_underlying_price:
                diagnostics[lane]["below_min_underlying_price_next_session"] += 1
                continue
            raw_direction = raw_directions.get(symbol)
            if raw_direction is None:
                diagnostics[lane]["no_direction_signal"] += 1
            direction = _allowed_direction(symbol, raw_direction, config)
            if direction is None:
                if raw_direction is not None:
                    diagnostics[lane]["direction_not_allowed"] += 1
                continue
            if lane == "stock" and (
                market_bias is None
                or (direction == "call" and market_bias != "bullish")
                or (direction == "put" and market_bias != "bearish")
            ):
                diagnostics[lane]["blocked_market_bias"] += 1
                continue
            if (
                lane == "etf"
                and direction == "put"
                and etf_bearish_count < config.etf_min_bearish_etf_count
            ):
                diagnostics[lane]["blocked_etf_breadth"] += 1
                continue
            if options[
                (options["symbol"] == symbol.upper()) & (options["date"] == entry_date)
            ].empty:
                diagnostics[lane]["missing_next_session_option_data"] += 1
                continue
            candidates = _candidate_contracts(
                options,
                symbol=symbol,
                quote_date=entry_date,
                option_type=direction,
                config=config,
            )
            if candidates.empty:
                diagnostics[lane]["no_contract_candidates"] += 1
                continue
            blocked_contracts = [
                contract_id
                for contract_id, eligible_date in contract_blocked_until.items()
                if entry_date <= eligible_date
            ]
            if blocked_contracts:
                candidates = candidates[
                    ~candidates["contract_id"].astype(str).isin(blocked_contracts)
                ].copy()
            if candidates.empty:
                diagnostics[lane]["all_candidates_blocked_by_contract_cooldown"] += 1
                continue
            candidates.attrs["target_abs_delta"] = config.target_abs_delta
            contract = _pick_contract(candidates)
            if contract is None:
                diagnostics[lane]["pick_contract_failed"] += 1
                continue
            movement_metrics: dict[str, float] | None = None
            if lane == "stock":
                _, movement_metrics = _stock_movement_sufficiency(signal_row, entry_row, contract)
            daily_candidates.append(
                {
                    "symbol": symbol,
                    "direction": direction,
                    "score": _candidate_score(signal_row, direction),
                    "signal_row": signal_row,
                    "entry_row": entry_row,
                    "underlying": underlying,
                    "signal_date": signal_date,
                    "entry_date": entry_date,
                    "options": options,
                    "contract": contract,
                    "movement_metrics": movement_metrics,
                }
            )

        daily_candidates.sort(
            key=lambda item: (
                item["score"],
                int(item["contract"]["volume"]),
                int(item["contract"]["open_interest"]),
                -float(item["contract"]["option_price"]),
            ),
            reverse=True,
        )

        trades_taken = 0
        lane_trades_taken = {"etf": 0, "stock": 0}
        for candidate in daily_candidates:
            if trades_taken >= config.max_trades_per_day:
                break
            symbol = candidate["symbol"]
            lane = _lane_name(symbol, config)
            entry_date = pd.Timestamp(candidate["entry_date"])
            if lane_trades_taken[lane] >= lane_trade_caps.get(lane, 1):
                diagnostics[lane]["lane_trade_cap_reached"] += 1
                continue
            if entry_date <= symbol_blocked_until.get(symbol, pd.Timestamp.min):
                diagnostics[lane]["blocked_symbol_cooldown_post_rank"] += 1
                continue
            contract = candidate["contract"]
            entry_price = max(0.01, float(contract["option_price"]) + config.slippage_per_contract)
            spread_cost = max(
                config.slippage_per_contract,
                float(contract.get("ask", 0) or 0) - float(contract.get("bid", 0) or 0),
            )
            lane_account_value = lane_account_values.get(lane, config.account_value)
            stop_price = max(0.01, entry_price * (1.0 - config.stop_loss_pct))
            size = calculate_position_size(
                account_value=lane_account_value,
                entry_price=entry_price,
                stop_price=stop_price,
                spread_cost=spread_cost,
                regime_multiplier=1.0,
                max_risk_pct=config.max_risk_pct,
                leg="full",
            )
            if size.contracts <= 0:
                diagnostics[lane]["size_zero"] += 1
                continue
            premium_ok, _ = max_premium_check(size.contracts, entry_price, lane_account_value)
            if not premium_ok:
                diagnostics[lane]["premium_cap_failed"] += 1
                continue
            total_premium = round(entry_price * 100 * size.contracts, 2)
            total_risk = round(float(size.total_risk), 2)
            pre_entry_book_state = _book_state(_active_positions(open_positions, entry_date))
            pre_entry_lane_state = pre_entry_book_state["by_lane"].get(
                lane,
                {
                    "open_positions": 0,
                    "open_gross_premium_dollars": 0.0,
                    "open_risk_dollars": 0.0,
                },
            )
            if float(
                pre_entry_lane_state["open_gross_premium_dollars"]
            ) + total_premium > lane_open_premium_caps.get(lane, overall_open_premium_cap):
                diagnostics[lane]["blocked_open_premium_cap"] += 1
                continue
            if (
                pre_entry_book_state["open_gross_premium_dollars"] + total_premium
                > overall_open_premium_cap
            ):
                diagnostics[lane]["blocked_overall_open_premium_cap"] += 1
                continue
            if float(
                pre_entry_lane_state["open_risk_dollars"]
            ) + total_risk > lane_open_risk_caps.get(lane, overall_open_risk_cap):
                diagnostics[lane]["blocked_open_risk_cap"] += 1
                continue
            if pre_entry_book_state["open_risk_dollars"] + total_risk > overall_open_risk_cap:
                diagnostics[lane]["blocked_overall_open_risk_cap"] += 1
                continue
            simulated = _simulate_trade(
                candidate["options"],
                candidate["underlying"],
                str(contract["contract_id"]),
                lane,
                candidate["direction"],
                entry_date,
                entry_price,
                candidate["entry_row"],
                config.hold_days,
                config.take_profit_pct,
                config.stop_loss_pct,
            )
            if simulated is None:
                diagnostics[lane]["simulate_trade_failed"] += 1
                continue
            if simulated["exit_reason"] == "underlying_invalidation":
                diagnostics[lane]["underlying_invalidation_exits"] += 1
            exit_price = max(0.01, float(simulated["exit_price"]) - config.slippage_per_contract)
            total_commission = config.commission_per_contract * size.contracts * 2
            total_pnl = round(
                ((exit_price - entry_price) * 100 * size.contracts) - total_commission, 2
            )
            exit_date = pd.Timestamp(simulated["exit_date"])
            movement_metrics = candidate.get("movement_metrics") or {}
            open_positions.append(
                {
                    "symbol": symbol.upper(),
                    "lane": lane,
                    "entry_date": entry_date,
                    "exit_date": exit_date,
                    "gross_premium_dollars": total_premium,
                    "total_risk_dollars": total_risk,
                }
            )
            post_entry_book_state = _book_state(_active_positions(open_positions, entry_date))
            post_entry_lane_state = post_entry_book_state["by_lane"].get(
                lane,
                {
                    "open_positions": 0,
                    "open_gross_premium_dollars": 0.0,
                    "open_risk_dollars": 0.0,
                },
            )
            peak_book_state = _update_peak_book_state(peak_book_state, post_entry_book_state)
            symbol_blocked_until[symbol] = exit_date
            contract_blocked_until[str(contract["contract_id"])] = exit_date + pd.Timedelta(
                days=config.contract_cooldown_days
            )
            if simulated["exit_reason"] in {"stop_loss", "underlying_invalidation"}:
                symbol_blocked_until[symbol] = exit_date + pd.Timedelta(
                    days=config.stop_loss_symbol_cooldown_days
                )
            signal_row = candidate["signal_row"]
            entry_row = candidate["entry_row"]
            trades.append(
                {
                    "symbol": symbol.upper(),
                    "lane": lane,
                    "signal_date": str(pd.Timestamp(candidate["signal_date"]).date()),
                    "date": str(entry_date.date()),
                    "decision_timing_model": DECISION_TIMING_MODEL,
                    "direction": candidate["direction"],
                    "signal_underlying_close": round(float(signal_row["close"]), 4),
                    "underlying_close": round(float(entry_row["close"]), 4),
                    "signal_score": round(float(candidate["score"]), 6),
                    "contract_id": str(contract["contract_id"]),
                    "dte": int(contract["dte"]),
                    "delta": round(float(contract["delta"]), 4),
                    "option_price": round(entry_price, 4),
                    "iv_percentile": round(float(contract.get("iv_percentile", 0.5) or 0.5), 4),
                    "volume": int(contract["volume"]),
                    "open_interest": int(contract["open_interest"]),
                    "signal_avg_abs_ret20": round(
                        float(movement_metrics.get("signal_avg_abs_ret20", 0.0)), 6
                    ),
                    "entry_avg_abs_ret20": round(
                        float(movement_metrics.get("entry_avg_abs_ret20", 0.0)), 6
                    ),
                    "realized_move_pct": round(
                        float(movement_metrics.get("realized_move_pct", 0.0)), 6
                    ),
                    "required_move_pct": round(
                        float(movement_metrics.get("required_move_pct", 0.0)), 6
                    ),
                    "movement_sufficiency_ratio": round(
                        float(movement_metrics.get("movement_sufficiency_ratio", 0.0)), 6
                    ),
                    "contracts": int(size.contracts),
                    "lane_capital_pct": round(float(effective_lane_capital_pct.get(lane, 1.0)), 6),
                    "lane_account_value": round(lane_account_value, 2),
                    "lane_open_premium_cap": round(
                        float(lane_open_premium_caps.get(lane, overall_open_premium_cap)), 2
                    ),
                    "lane_open_risk_cap": round(
                        float(lane_open_risk_caps.get(lane, overall_open_risk_cap)), 2
                    ),
                    "risk_budget": round(float(size.risk_budget), 2),
                    "risk_per_contract": round(float(size.risk_per_contract), 2),
                    "total_risk_dollars": total_risk,
                    "pre_entry_open_positions": int(pre_entry_book_state["open_positions"]),
                    "pre_entry_open_gross_premium_dollars": round(
                        float(pre_entry_book_state["open_gross_premium_dollars"]), 2
                    ),
                    "pre_entry_open_risk_dollars": round(
                        float(pre_entry_book_state["open_risk_dollars"]), 2
                    ),
                    "pre_entry_lane_open_gross_premium_dollars": round(
                        float(pre_entry_lane_state["open_gross_premium_dollars"]), 2
                    ),
                    "pre_entry_lane_open_risk_dollars": round(
                        float(pre_entry_lane_state["open_risk_dollars"]), 2
                    ),
                    "post_entry_open_positions": int(post_entry_book_state["open_positions"]),
                    "post_entry_open_gross_premium_dollars": round(
                        float(post_entry_book_state["open_gross_premium_dollars"]), 2
                    ),
                    "post_entry_open_risk_dollars": round(
                        float(post_entry_book_state["open_risk_dollars"]), 2
                    ),
                    "post_entry_lane_open_gross_premium_dollars": round(
                        float(post_entry_lane_state["open_gross_premium_dollars"]), 2
                    ),
                    "post_entry_lane_open_risk_dollars": round(
                        float(post_entry_lane_state["open_risk_dollars"]), 2
                    ),
                    "gross_premium_dollars": total_premium,
                    "exit_date": simulated["exit_date"],
                    "exit_price": round(exit_price, 4),
                    "exit_underlying_close": simulated["exit_underlying_close"],
                    "exit_reason": simulated["exit_reason"],
                    "intended_take_profit_price": simulated["intended_take_profit_price"],
                    "intended_stop_price": simulated["intended_stop_price"],
                    "intended_underlying_invalidation_close": simulated[
                        "intended_underlying_invalidation_close"
                    ],
                    "take_profit_overshoot_pct": simulated["take_profit_overshoot_pct"],
                    "stop_overshoot_pct": simulated["stop_overshoot_pct"],
                    "pnl_dollars": total_pnl,
                    "pnl_pct": round((total_pnl / total_premium) * 100, 2)
                    if total_premium > 0
                    else 0.0,
                }
            )
            trades_taken += 1
            lane_trades_taken[lane] += 1
            diagnostics[lane]["trades_taken"] += 1
    ending_book_state = (
        _book_state(_active_positions(open_positions, all_signal_dates[-1]))
        if all_signal_dates
        else _book_state([])
    )
    book_state = {
        "effective_lane_capital_pct": {
            lane: round(float(lane_pct), 6) for lane, lane_pct in effective_lane_capital_pct.items()
        },
        "lane_trade_caps": {lane: int(cap) for lane, cap in lane_trade_caps.items()},
        "lane_account_values": {
            lane: round(float(account_value), 2)
            for lane, account_value in lane_account_values.items()
        },
        "lane_open_premium_caps": {
            lane: round(float(cap), 2) for lane, cap in lane_open_premium_caps.items()
        },
        "lane_open_risk_caps": {
            lane: round(float(cap), 2) for lane, cap in lane_open_risk_caps.items()
        },
        "overall_open_premium_cap": overall_open_premium_cap,
        "overall_open_risk_cap": overall_open_risk_cap,
        "max_open_positions_setting": int(settings.risk.max_open_positions),
        "ending_as_of": str(pd.Timestamp(all_signal_dates[-1]).date())
        if all_signal_dates
        else None,
        "ending": ending_book_state,
        "peak": peak_book_state,
    }
    return trades, {lane: dict(counts) for lane, counts in diagnostics.items()}, book_state


def _summarize(
    trades: list[dict],
    diagnostics: dict,
    book_state: dict,
    available_symbols: list[str],
    missing_symbols: list[str],
) -> dict:
    wins = [t for t in trades if t["pnl_dollars"] > 0]
    losses = [t for t in trades if t["pnl_dollars"] < 0]
    stopped = [t for t in trades if t["exit_reason"] == "stop_loss"]
    take_profits = [t for t in trades if t["exit_reason"] == "take_profit"]
    gross_premium = round(sum(t["gross_premium_dollars"] for t in trades), 2)
    net = round(sum(t["pnl_dollars"] for t in trades), 2)
    by_symbol: dict[str, dict] = {}
    for symbol in sorted({t["symbol"] for t in trades}):
        rows = [t for t in trades if t["symbol"] == symbol]
        by_symbol[symbol] = {
            "trades": len(rows),
            "wins": sum(1 for t in rows if t["pnl_dollars"] > 0),
            "losses": sum(1 for t in rows if t["pnl_dollars"] < 0),
            "net_pnl_dollars": round(sum(t["pnl_dollars"] for t in rows), 2),
        }
    by_lane: dict[str, dict] = {}
    for lane in sorted({t["lane"] for t in trades}):
        rows = [t for t in trades if t["lane"] == lane]
        lane_gross = round(sum(t["gross_premium_dollars"] for t in rows), 2)
        lane_net = round(sum(t["pnl_dollars"] for t in rows), 2)
        by_lane[lane] = {
            "trades": len(rows),
            "wins": sum(1 for t in rows if t["pnl_dollars"] > 0),
            "losses": sum(1 for t in rows if t["pnl_dollars"] < 0),
            "gross_premium": lane_gross,
            "net_pnl_dollars": lane_net,
            "roi_on_premium": round((lane_net / lane_gross) * 100, 2) if lane_gross > 0 else 0.0,
        }
    return {
        "trades_taken": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades), 4) if trades else 0.0,
        "gross_premium": gross_premium,
        "net_pnl_dollars": net,
        "roi_on_premium": round((net / gross_premium) * 100, 2) if gross_premium > 0 else 0.0,
        "by_symbol": by_symbol,
        "by_lane": by_lane,
        "diagnostics": diagnostics,
        "book_state": book_state,
        "exit_quality": {
            "stopped_trades": len(stopped),
            "avg_stop_overshoot_pct": round(
                sum(float(t["stop_overshoot_pct"]) for t in stopped) / len(stopped),
                4,
            )
            if stopped
            else 0.0,
            "max_stop_overshoot_pct": round(
                max(float(t["stop_overshoot_pct"]) for t in stopped),
                4,
            )
            if stopped
            else 0.0,
            "take_profit_trades": len(take_profits),
            "avg_take_profit_overshoot_pct": round(
                sum(float(t["take_profit_overshoot_pct"]) for t in take_profits)
                / len(take_profits),
                4,
            )
            if take_profits
            else 0.0,
            "max_take_profit_overshoot_pct": round(
                max(float(t["take_profit_overshoot_pct"]) for t in take_profits),
                4,
            )
            if take_profits
            else 0.0,
        },
        "available_symbols": available_symbols,
        "missing_symbols": missing_symbols,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run local daily options backtest on downloaded parquet data"
    )
    parser.add_argument(
        "--symbols", default="spy,aapl,amzn,msft,nvda,tsla,bac,xle,cmcsa,csco,abt,adbe,amd,avgo"
    )
    parser.add_argument("--start-date", default="2022-01-01")
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--min-underlying-price", type=float, default=20.0)
    parser.add_argument("--min-option-volume", type=int, default=50)
    parser.add_argument("--min-open-interest", type=int, default=200)
    parser.add_argument("--min-dte", type=int, default=20)
    parser.add_argument("--max-dte", type=int, default=60)
    parser.add_argument("--min-abs-delta", type=float, default=0.25)
    parser.add_argument("--max-abs-delta", type=float, default=0.60)
    parser.add_argument("--target-abs-delta", type=float, default=0.40)
    parser.add_argument("--max-premium", type=float, default=18.0)
    parser.add_argument("--hold-days", type=int, default=7)
    parser.add_argument("--take-profit-pct", type=float, default=0.35)
    parser.add_argument("--stop-loss-pct", type=float, default=0.20)
    parser.add_argument("--contract-cooldown-days", type=int, default=5)
    parser.add_argument("--stop-loss-symbol-cooldown-days", type=int, default=2)
    parser.add_argument("--max-trades-per-day", type=int, default=3)
    parser.add_argument("--etf-symbols", default="spy,qqq,iwm")
    parser.add_argument("--stock-allowed-directions", default="call")
    parser.add_argument("--etf-allowed-directions", default="put")
    parser.add_argument("--account-value", type=float, default=30000.0)
    parser.add_argument("--max-risk-pct", type=float, default=0.01)
    parser.add_argument("--etf-capital-pct", type=float, default=0.65)
    parser.add_argument("--stock-capital-pct", type=float, default=0.35)
    parser.add_argument("--min-iv-percentile-for-calls", type=float, default=0.50)
    parser.add_argument("--max-iv-percentile-for-calls", type=float, default=0.80)
    parser.add_argument("--max-iv-percentile-for-puts", type=float, default=0.50)
    parser.add_argument("--slippage-per-contract", type=float, default=0.05)
    parser.add_argument("--commission-per-contract", type=float, default=0.65)
    parser.add_argument("--stock-call-ret5-min", type=float, default=0.02)
    parser.add_argument("--stock-put-ret5-max", type=float, default=-0.02)
    parser.add_argument("--stock-put-low-proximity", type=float, default=1.015)
    parser.add_argument("--min-market-bias-count", type=int, default=1)
    parser.add_argument("--min-market-bias-ratio", type=float, default=0.0)
    parser.add_argument("--etf-min-bearish-etf-count", type=int, default=1)
    parser.add_argument("--output-dir", default="logs")
    args = parser.parse_args()

    config = BacktestConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        symbols=[s.strip().lower() for s in args.symbols.split(",") if s.strip()],
        min_underlying_price=args.min_underlying_price,
        min_option_volume=args.min_option_volume,
        min_open_interest=args.min_open_interest,
        min_dte=args.min_dte,
        max_dte=args.max_dte,
        min_abs_delta=args.min_abs_delta,
        max_abs_delta=args.max_abs_delta,
        target_abs_delta=args.target_abs_delta,
        max_premium=args.max_premium,
        hold_days=args.hold_days,
        take_profit_pct=args.take_profit_pct,
        stop_loss_pct=args.stop_loss_pct,
        contract_cooldown_days=args.contract_cooldown_days,
        stop_loss_symbol_cooldown_days=args.stop_loss_symbol_cooldown_days,
        max_trades_per_day=args.max_trades_per_day,
        etf_symbols=[s.strip().lower() for s in args.etf_symbols.split(",") if s.strip()],
        stock_allowed_directions=[
            s.strip().lower() for s in args.stock_allowed_directions.split(",") if s.strip()
        ],
        etf_allowed_directions=[
            s.strip().lower() for s in args.etf_allowed_directions.split(",") if s.strip()
        ],
        account_value=args.account_value,
        max_risk_pct=args.max_risk_pct,
        etf_capital_pct=args.etf_capital_pct,
        stock_capital_pct=args.stock_capital_pct,
        min_iv_percentile_for_calls=args.min_iv_percentile_for_calls,
        max_iv_percentile_for_calls=args.max_iv_percentile_for_calls,
        max_iv_percentile_for_puts=args.max_iv_percentile_for_puts,
        slippage_per_contract=args.slippage_per_contract,
        commission_per_contract=args.commission_per_contract,
        stock_call_ret5_min=args.stock_call_ret5_min,
        stock_put_ret5_max=args.stock_put_ret5_max,
        stock_put_low_proximity=args.stock_put_low_proximity,
        min_market_bias_count=args.min_market_bias_count,
        min_market_bias_ratio=args.min_market_bias_ratio,
        etf_min_bearish_etf_count=args.etf_min_bearish_etf_count,
    )

    started = datetime.now()
    symbol_data: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    missing_symbols: list[str] = []
    for symbol in config.symbols:
        loaded = _load_symbol_data(symbol, config)
        if loaded is not None:
            symbol_data[symbol] = loaded
        else:
            missing_symbols.append(symbol)

    trades, diagnostics, book_state = _run_portfolio(symbol_data, config)

    summary = _summarize(
        trades, diagnostics, book_state, sorted(symbol_data.keys()), missing_symbols
    )
    research_metadata = {
        "decision_timing_model": DECISION_TIMING_MODEL,
        "signal_timestamp": "daily_close_signal_date",
        "entry_timestamp": "next_session_close_option_quote",
        "exit_timestamp": "subsequent_daily_option_quotes",
        "causal_entry_lookahead_removed": True,
        "book_state_model": "lane_normalized_open_book_accounting",
    }
    payload = {
        "research_metadata": research_metadata,
        "summary": {
            "started_at": started.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "decision_timing_model": DECISION_TIMING_MODEL,
            **config.__dict__,
            **summary,
        },
        "trades": trades[:5000],
    }
    out = (
        Path(args.output_dir)
        / f"local_options_daily_backtest_{started.strftime('%Y%m%d_%H%M%S_%f')}.json"
    )
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Local options daily backtest saved to {out}")
    print(json.dumps(payload["summary"], indent=2))


if __name__ == "__main__":
    main()
