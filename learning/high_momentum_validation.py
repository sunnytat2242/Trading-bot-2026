from __future__ import annotations

import asyncio
import csv
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from config.settings import settings
from data.brokers import BrokerBar, OptionContract, active_broker
from features.technical import _atr
from learning.near_miss_lane_research import build_events, load_rows
from services.options_backtest.alpaca_data import AlpacaHistoricalOptionsLoader
from strategy.options_policy import resolve_options_policy

ET = ZoneInfo("America/New_York")
HM_LANE = "high_momentum_continuation"


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_datetime(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _trade_date(value: str) -> str:
    return value[:10]


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def _fmt_num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


@dataclass(slots=True)
class ValidationSpec:
    event_id: str
    trade_date: str
    symbol: str
    side: str
    lane: str
    reason_family: str
    observations: int
    event_start_timestamp: str
    representative_timestamp: str
    representative_rv_actual: float | None
    representative_break_distance_actual: float | None
    representative_intraday_chg_actual: float | None
    representative_spot_price: float | None
    representative_near_miss_score: float | None
    flow_primary_detected: bool
    flow_primary_confidence: float | None
    inferred_hm_mode: str


@dataclass(slots=True)
class ValidationRow:
    event_id: str
    trade_date: str
    symbol: str
    side: str
    lane: str
    hm_mode: str
    reason_family: str
    observations: int
    event_start_timestamp: str
    representative_timestamp: str
    entry_price: float | None
    rv_actual: float | None
    break_distance_actual: float | None
    intraday_chg_actual: float | None
    near_miss_score: float | None
    flow_primary_detected: bool
    flow_primary_confidence: float | None
    atr_14: float | None
    atr_pct: float | None
    break_distance_atr: float | None
    session_range_so_far_pct: float | None
    distance_to_session_high_pct: float | None
    distance_to_session_low_pct: float | None
    distance_to_directional_extreme_pct: float | None
    close_return_15m: float | None
    close_return_30m: float | None
    mfe_15m: float | None
    mae_15m: float | None
    mfe_30m: float | None
    mae_30m: float | None
    minutes_to_mfe_30m: float | None
    minutes_to_mae_30m: float | None
    option_symbol: str | None
    option_entry_price: float | None
    option_return_15m: float | None
    option_return_30m: float | None
    option_mfe_30m: float | None
    option_mae_30m: float | None
    option_minutes_to_mfe_30m: float | None
    option_minutes_to_mae_30m: float | None
    option_bars_found: int
    option_contract_source: str | None


def _event_id(row: dict[str, str]) -> str:
    reason = (row.get("reject_reason") or "").split(":", 1)[0].strip()
    return "|".join(
        [
            _trade_date(row.get("timestamp") or ""),
            (row.get("symbol") or "").strip().upper(),
            (row.get("side") or "").strip().upper(),
            reason,
        ]
    )


def _choose_representative_row(event_rows: list[dict[str, str]]) -> dict[str, str]:
    return max(
        event_rows,
        key=lambda row: (
            _safe_float(row.get("near_miss_score")) or 0.0,
            _safe_float(row.get("rv_actual")) or 0.0,
            row.get("timestamp") or "",
        ),
    )


def _side_sign(side: str) -> int:
    return 1 if side == "CALL" else -1


def _mode_allows_same_bar_extreme_flow(
    *,
    side: str,
    reason_family: str,
    rv_actual: float | None,
    break_distance_actual: float | None,
    intraday_chg_actual: float | None,
) -> bool:
    cfg = settings.freshness_gate
    if reason_family != "first_bar_breakdown_lacks_confirmation":
        return False
    if (rv_actual or 0.0) < cfg.high_momentum_continuation_extreme_volume_ratio_min:
        return False
    if (break_distance_actual or 0.0) < cfg.high_momentum_continuation_same_bar_break_distance_min:
        return False
    if intraday_chg_actual is None:
        return False
    if side == "CALL":
        return intraday_chg_actual >= -cfg.high_momentum_continuation_adverse_intraday_tolerance
    return intraday_chg_actual <= cfg.high_momentum_continuation_adverse_intraday_tolerance


def _mode_allows_live_break(
    *, rv_actual: float | None, break_distance_actual: float | None
) -> bool:
    cfg = settings.freshness_gate
    return (rv_actual or 0.0) >= cfg.high_momentum_continuation_volume_ratio_min and (
        break_distance_actual or 0.0
    ) >= cfg.high_momentum_continuation_break_distance_min


def _mode_allows_recent_impulse_memory(
    *,
    side: str,
    rv_actual: float | None,
    break_distance_actual: float | None,
    intraday_chg_actual: float | None,
) -> bool:
    cfg = settings.freshness_gate
    if (rv_actual or 0.0) < cfg.high_momentum_continuation_extreme_volume_ratio_min:
        return False
    if (break_distance_actual or 0.0) < -cfg.high_momentum_continuation_recent_retrace_tolerance:
        return False
    if intraday_chg_actual is None:
        return False
    if side == "CALL":
        return intraday_chg_actual >= -cfg.high_momentum_continuation_adverse_intraday_tolerance
    return intraday_chg_actual <= cfg.high_momentum_continuation_adverse_intraday_tolerance


def infer_high_momentum_mode(
    *,
    side: str,
    reason_family: str,
    rv_actual: float | None,
    break_distance_actual: float | None,
    intraday_chg_actual: float | None,
) -> str:
    if _mode_allows_same_bar_extreme_flow(
        side=side,
        reason_family=reason_family,
        rv_actual=rv_actual,
        break_distance_actual=break_distance_actual,
        intraday_chg_actual=intraday_chg_actual,
    ):
        return "same_bar_extreme_flow"
    if _mode_allows_live_break(
        rv_actual=rv_actual,
        break_distance_actual=break_distance_actual,
    ):
        return "live_break"
    if _mode_allows_recent_impulse_memory(
        side=side,
        rv_actual=rv_actual,
        break_distance_actual=break_distance_actual,
        intraday_chg_actual=intraday_chg_actual,
    ):
        return "recent_impulse_memory"
    return "unclassified_hm"


def build_validation_specs(
    rows: list[dict[str, str]],
    *,
    lane: str = HM_LANE,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[ValidationSpec]:
    events = build_events(rows)
    grouped_rows: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        grouped_rows[_event_id(row)].append(row)

    specs: list[ValidationSpec] = []
    for event in events:
        if event.lane != lane:
            continue
        if start_date and event.trade_date < start_date:
            continue
        if end_date and event.trade_date > end_date:
            continue
        event_rows = grouped_rows.get(event.event_id, [])
        if not event_rows:
            continue
        representative = _choose_representative_row(event_rows)
        rv_actual = _safe_float(representative.get("rv_actual"))
        break_distance_actual = _safe_float(representative.get("break_distance_actual"))
        intraday_actual = _safe_float(representative.get("intraday_chg_actual"))
        hm_mode = infer_high_momentum_mode(
            side=event.side,
            reason_family=event.reason_family,
            rv_actual=rv_actual,
            break_distance_actual=break_distance_actual,
            intraday_chg_actual=intraday_actual,
        )
        specs.append(
            ValidationSpec(
                event_id=event.event_id,
                trade_date=event.trade_date,
                symbol=event.symbol,
                side=event.side,
                lane=event.lane,
                reason_family=event.reason_family,
                observations=event.observations,
                event_start_timestamp=event.start_timestamp,
                representative_timestamp=representative.get("timestamp") or event.start_timestamp,
                representative_rv_actual=rv_actual,
                representative_break_distance_actual=break_distance_actual,
                representative_intraday_chg_actual=intraday_actual,
                representative_spot_price=_safe_float(representative.get("spot_price_actual"))
                or event.first_spot_price,
                representative_near_miss_score=_safe_float(representative.get("near_miss_score"))
                or event.max_near_miss_score,
                flow_primary_detected=event.flow_primary_detected,
                flow_primary_confidence=event.max_flow_primary_confidence,
                inferred_hm_mode=hm_mode,
            )
        )
    return sorted(specs, key=lambda spec: spec.representative_timestamp)


def _compute_path_metrics(
    *,
    side: str,
    entry_price: float,
    entry_time: datetime,
    bars: list[BrokerBar],
    minutes: int,
) -> dict[str, float | None]:
    if not bars or entry_price <= 0:
        return {
            "close_return": None,
            "mfe": None,
            "mae": None,
            "minutes_to_mfe": None,
            "minutes_to_mae": None,
        }

    cutoff = entry_time + timedelta(minutes=minutes)
    window = [bar for bar in bars if bar.timestamp <= cutoff]
    if not window:
        return {
            "close_return": None,
            "mfe": None,
            "mae": None,
            "minutes_to_mfe": None,
            "minutes_to_mae": None,
        }

    sign = _side_sign(side)
    favorable_points: list[tuple[float, BrokerBar]] = []
    adverse_points: list[tuple[float, BrokerBar]] = []
    for bar in window:
        favorable_price = bar.high if side == "CALL" else bar.low
        adverse_price = bar.low if side == "CALL" else bar.high
        favorable = sign * ((favorable_price - entry_price) / entry_price)
        adverse = sign * ((adverse_price - entry_price) / entry_price)
        favorable_points.append((favorable, bar))
        adverse_points.append((adverse, bar))

    close_return = sign * ((window[-1].close - entry_price) / entry_price)
    mfe_value, mfe_bar = max(favorable_points, key=lambda item: item[0])
    mae_value, mae_bar = min(adverse_points, key=lambda item: item[0])
    return {
        "close_return": close_return,
        "mfe": mfe_value,
        "mae": mae_value,
        "minutes_to_mfe": max((mfe_bar.timestamp - entry_time).total_seconds() / 60.0, 0.0),
        "minutes_to_mae": max((mae_bar.timestamp - entry_time).total_seconds() / 60.0, 0.0),
    }


def _daily_atr_14(bars: list[BrokerBar]) -> float | None:
    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    if len(ordered) < 2:
        return None
    highs = np.array([bar.high for bar in ordered], dtype=float)
    lows = np.array([bar.low for bar in ordered], dtype=float)
    closes = np.array([bar.close for bar in ordered], dtype=float)
    atr = _atr(highs, lows, closes, 14)
    return atr or None


def _session_metrics(
    *,
    side: str,
    entry_price: float,
    session_bars: list[BrokerBar],
) -> dict[str, float | None]:
    if not session_bars or entry_price <= 0:
        return {
            "session_range_so_far_pct": None,
            "distance_to_session_high_pct": None,
            "distance_to_session_low_pct": None,
            "distance_to_directional_extreme_pct": None,
        }
    session_high = max(bar.high for bar in session_bars)
    session_low = min(bar.low for bar in session_bars)
    distance_high = (session_high - entry_price) / entry_price
    distance_low = (entry_price - session_low) / entry_price
    directional = distance_high if side == "CALL" else distance_low
    return {
        "session_range_so_far_pct": (session_high - session_low) / entry_price,
        "distance_to_session_high_pct": distance_high,
        "distance_to_session_low_pct": distance_low,
        "distance_to_directional_extreme_pct": directional,
    }


def _bar_time_local(bar: BrokerBar) -> datetime:
    return bar.timestamp.astimezone(ET)


class ValidationBuilder:
    def __init__(self) -> None:
        self._minute_cache: dict[tuple[str, str], list[BrokerBar]] = {}
        self._daily_cache: dict[tuple[str, str], list[BrokerBar]] = {}
        self._contracts_cache: dict[tuple[str, str], list[OptionContract]] = {}
        self._options_loader = AlpacaHistoricalOptionsLoader()

    async def _load_minute_bars(self, symbol: str, trade_date: str) -> list[BrokerBar]:
        key = (symbol, trade_date)
        if key in self._minute_cache:
            return self._minute_cache[key]
        day = datetime.fromisoformat(trade_date).date()
        start_local = datetime.combine(day, time(9, 30), tzinfo=ET)
        end_local = datetime.combine(day, time(16, 0), tzinfo=ET)
        bars = await active_broker.get_bars(
            symbol,
            "1Min",
            start_local.astimezone(UTC),
            end_local.astimezone(UTC),
            limit=2000,
        )
        self._minute_cache[key] = bars
        return bars

    async def _load_daily_bars(self, symbol: str, trade_date: str) -> list[BrokerBar]:
        key = (symbol, trade_date)
        if key in self._daily_cache:
            return self._daily_cache[key]
        day = datetime.fromisoformat(trade_date).date()
        start = datetime.combine(day - timedelta(days=60), time(0, 0), tzinfo=UTC)
        end = datetime.combine(day, time(0, 0), tzinfo=UTC)
        bars = await active_broker.get_bars(symbol, "1Day", start, end, limit=90)
        filtered = [bar for bar in bars if _bar_time_local(bar).date() < day]
        self._daily_cache[key] = filtered
        return filtered

    async def _load_contracts(self, symbol: str, side: str) -> list[OptionContract]:
        key = (symbol, side)
        if key in self._contracts_cache:
            return self._contracts_cache[key]
        right = "C" if side == "CALL" else "P"
        contracts = await active_broker.get_option_contracts(symbol, right=right)
        self._contracts_cache[key] = contracts
        return contracts

    async def _select_option_contract(
        self,
        *,
        symbol: str,
        side: str,
        trade_time: datetime,
        entry_price: float,
    ) -> tuple[str | None, list[Any], str | None]:
        if entry_price <= 0:
            return None, [], None
        policy = resolve_options_policy()
        contracts = await self._load_contracts(symbol, side)
        trade_date = trade_time.astimezone(ET).date()
        target_dte = round((policy.preferred_dte_min + policy.preferred_dte_max) / 2)
        min_strike = entry_price * (1 - policy.max_strike_distance_pct)
        max_strike = entry_price * (1 + policy.max_strike_distance_pct)
        filtered = [
            contract
            for contract in contracts
            if policy.min_dte <= (contract.expiry - trade_date).days <= policy.max_dte
            and min_strike <= contract.strike <= max_strike
        ]
        if not filtered:
            filtered = [
                contract for contract in contracts if min_strike <= contract.strike <= max_strike
            ]
        if not filtered:
            return None, [], None

        preferred: list[OptionContract] = sorted(
            filtered,
            key=lambda contract: (
                0
                if policy.preferred_dte_min
                <= (contract.expiry - trade_date).days
                <= policy.preferred_dte_max
                else 1,
                abs((contract.expiry - trade_date).days - target_dte),
                abs(contract.strike - entry_price) / entry_price,
            ),
        )[:12]

        start = trade_time.astimezone(UTC)
        end = start + timedelta(minutes=31)
        bars = await self._options_loader.fetch_historical_bars(
            symbols=[contract.contract_id for contract in preferred],
            start=start,
            end=end,
            timeframe="1Min",
            limit=5000,
        )
        grouped: defaultdict[str, list[Any]] = defaultdict(list)
        for bar in bars:
            grouped[bar.symbol].append(bar)
        for contract in preferred:
            if grouped.get(contract.contract_id):
                return contract.contract_id, grouped[contract.contract_id], "alpaca_nearest_spot"
        return None, [], None

    async def build_row(self, spec: ValidationSpec) -> ValidationRow:
        trade_time = _to_datetime(spec.representative_timestamp)
        entry_price = spec.representative_spot_price
        minute_bars = await self._load_minute_bars(spec.symbol, spec.trade_date)
        session_bars = [
            bar for bar in minute_bars if _bar_time_local(bar) <= trade_time.astimezone(ET)
        ]
        future_bars = [bar for bar in minute_bars if bar.timestamp >= trade_time.astimezone(UTC)]
        daily_bars = await self._load_daily_bars(spec.symbol, spec.trade_date)
        atr_14 = _daily_atr_14(daily_bars)
        atr_pct = (atr_14 / entry_price) if atr_14 and entry_price else None
        break_distance_atr = (
            (spec.representative_break_distance_actual * entry_price) / atr_14
            if spec.representative_break_distance_actual is not None and atr_14 and entry_price
            else None
        )
        metrics_15m = _compute_path_metrics(
            side=spec.side,
            entry_price=entry_price or 0.0,
            entry_time=trade_time.astimezone(UTC),
            bars=future_bars,
            minutes=15,
        )
        metrics_30m = _compute_path_metrics(
            side=spec.side,
            entry_price=entry_price or 0.0,
            entry_time=trade_time.astimezone(UTC),
            bars=future_bars,
            minutes=30,
        )
        session = _session_metrics(
            side=spec.side,
            entry_price=entry_price or 0.0,
            session_bars=session_bars,
        )

        option_symbol, option_bars, option_source = await self._select_option_contract(
            symbol=spec.symbol,
            side=spec.side,
            trade_time=trade_time,
            entry_price=entry_price or 0.0,
        )
        option_entry_price = option_bars[0].close if option_bars else None
        option_metrics_15m = _compute_path_metrics(
            side="CALL",
            entry_price=option_entry_price or 0.0,
            entry_time=trade_time.astimezone(UTC),
            bars=[
                BrokerBar(
                    symbol=bar.symbol,
                    timestamp=bar.timestamp,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                )
                for bar in option_bars
            ],
            minutes=15,
        )
        option_metrics_30m = _compute_path_metrics(
            side="CALL",
            entry_price=option_entry_price or 0.0,
            entry_time=trade_time.astimezone(UTC),
            bars=[
                BrokerBar(
                    symbol=bar.symbol,
                    timestamp=bar.timestamp,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                )
                for bar in option_bars
            ],
            minutes=30,
        )

        return ValidationRow(
            event_id=spec.event_id,
            trade_date=spec.trade_date,
            symbol=spec.symbol,
            side=spec.side,
            lane=spec.lane,
            hm_mode=spec.inferred_hm_mode,
            reason_family=spec.reason_family,
            observations=spec.observations,
            event_start_timestamp=spec.event_start_timestamp,
            representative_timestamp=spec.representative_timestamp,
            entry_price=entry_price,
            rv_actual=spec.representative_rv_actual,
            break_distance_actual=spec.representative_break_distance_actual,
            intraday_chg_actual=spec.representative_intraday_chg_actual,
            near_miss_score=spec.representative_near_miss_score,
            flow_primary_detected=spec.flow_primary_detected,
            flow_primary_confidence=spec.flow_primary_confidence,
            atr_14=atr_14,
            atr_pct=atr_pct,
            break_distance_atr=break_distance_atr,
            session_range_so_far_pct=session["session_range_so_far_pct"],
            distance_to_session_high_pct=session["distance_to_session_high_pct"],
            distance_to_session_low_pct=session["distance_to_session_low_pct"],
            distance_to_directional_extreme_pct=session["distance_to_directional_extreme_pct"],
            close_return_15m=metrics_15m["close_return"],
            close_return_30m=metrics_30m["close_return"],
            mfe_15m=metrics_15m["mfe"],
            mae_15m=metrics_15m["mae"],
            mfe_30m=metrics_30m["mfe"],
            mae_30m=metrics_30m["mae"],
            minutes_to_mfe_30m=metrics_30m["minutes_to_mfe"],
            minutes_to_mae_30m=metrics_30m["minutes_to_mae"],
            option_symbol=option_symbol,
            option_entry_price=option_entry_price,
            option_return_15m=option_metrics_15m["close_return"],
            option_return_30m=option_metrics_30m["close_return"],
            option_mfe_30m=option_metrics_30m["mfe"],
            option_mae_30m=option_metrics_30m["mae"],
            option_minutes_to_mfe_30m=option_metrics_30m["minutes_to_mfe"],
            option_minutes_to_mae_30m=option_metrics_30m["minutes_to_mae"],
            option_bars_found=len(option_bars),
            option_contract_source=option_source,
        )


async def build_validation_rows(specs: list[ValidationSpec]) -> list[ValidationRow]:
    builder = ValidationBuilder()
    rows: list[ValidationRow] = []
    for spec in specs:
        rows.append(await builder.build_row(spec))
    return rows


def summarize_validation_rows(rows: list[ValidationRow]) -> dict[str, Any]:
    mode_counts = Counter(row.hm_mode for row in rows)
    summaries: dict[str, dict[str, Any]] = {}
    for mode in sorted(mode_counts):
        mode_rows = [row for row in rows if row.hm_mode == mode]
        option_rows = [row for row in mode_rows if row.option_return_30m is not None]
        summaries[mode] = {
            "events": len(mode_rows),
            "avg_close_return_30m": _mean(
                [row.close_return_30m for row in mode_rows if row.close_return_30m is not None]
            ),
            "avg_mfe_30m": _mean([row.mfe_30m for row in mode_rows if row.mfe_30m is not None]),
            "avg_mae_30m": _mean([row.mae_30m for row in mode_rows if row.mae_30m is not None]),
            "avg_distance_to_directional_extreme_pct": _mean(
                [
                    row.distance_to_directional_extreme_pct
                    for row in mode_rows
                    if row.distance_to_directional_extreme_pct is not None
                ]
            ),
            "option_coverage": len(option_rows),
            "avg_option_return_30m": _mean(
                [row.option_return_30m for row in option_rows if row.option_return_30m is not None]
            ),
            "avg_option_mfe_30m": _mean(
                [row.option_mfe_30m for row in option_rows if row.option_mfe_30m is not None]
            ),
            "avg_option_mae_30m": _mean(
                [row.option_mae_30m for row in option_rows if row.option_mae_30m is not None]
            ),
            "option_positive_rate_30m": _mean(
                [1.0 if (row.option_return_30m or 0.0) > 0 else 0.0 for row in option_rows]
            ),
        }
    return {"events": len(rows), "mode_counts": mode_counts, "mode_summaries": summaries}


def render_validation_markdown(summary: dict[str, Any], rows: list[ValidationRow]) -> str:
    lines: list[str] = []
    lines.append("# High-Momentum Lane Validation")
    lines.append("")
    lines.append(
        "This report is a research-only validation set for the `high_momentum_continuation` lane. "
        "It adds event-level MFE/MAE, ATR-normalized features, session-extension features, and "
        "best-effort option-bar outcomes."
    )
    lines.append("")
    lines.append("Important caveats:")
    lines.append(
        "- Underlying path metrics use Alpaca stock bars and the representative near-miss timestamp."
    )
    lines.append(
        "- Option outcomes are approximate. Contract selection is replayed using current policy windows plus historical bar availability, not a full historical chain snapshot."
    )
    lines.append(
        "- This report is meant for validation and failure-mode analysis, not direct production tuning."
    )
    lines.append("")
    lines.append(f"- Events analyzed: `{summary['events']}`")
    lines.append(f"- HM mode mix: `{dict(summary['mode_counts'])}`")
    lines.append("")
    lines.append(
        "| HM Mode | Events | 30m Close Avg | 30m MFE Avg | 30m MAE Avg | Avg Dist to Dir Extreme | Option Coverage | 30m Option Avg | 30m Option Positive |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for mode, mode_summary in sorted(summary["mode_summaries"].items()):
        lines.append(
            "| "
            + " | ".join(
                [
                    mode,
                    str(mode_summary["events"]),
                    _pct(mode_summary["avg_close_return_30m"]),
                    _pct(mode_summary["avg_mfe_30m"]),
                    _pct(mode_summary["avg_mae_30m"]),
                    _pct(mode_summary["avg_distance_to_directional_extreme_pct"]),
                    str(mode_summary["option_coverage"]),
                    _pct(mode_summary["avg_option_return_30m"]),
                    _pct(mode_summary["option_positive_rate_30m"]),
                ]
            )
            + " |"
        )
    lines.append("")
    lines.append("## Event Detail")
    lines.append("")
    lines.append(
        "| Symbol | Side | HM Mode | Time | RV | Break | Intraday | Dist to Dir Extreme | 30m Close | 30m MFE | 30m MAE | Option 30m | Option Symbol |"
    )
    lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                [
                    row.symbol,
                    row.side,
                    row.hm_mode,
                    row.representative_timestamp[11:16],
                    _fmt_num(row.rv_actual, 1),
                    _pct(row.break_distance_actual),
                    _pct(row.intraday_chg_actual),
                    _pct(row.distance_to_directional_extreme_pct),
                    _pct(row.close_return_30m),
                    _pct(row.mfe_30m),
                    _pct(row.mae_30m),
                    _pct(row.option_return_30m),
                    row.option_symbol or "n/a",
                ]
            )
            + " |"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def write_validation_csv(path: Path, rows: list[ValidationRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        if not rows:
            handle.write("")
            return
        writer = csv.DictWriter(handle, fieldnames=list(asdict(rows[0]).keys()))
        writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))


async def build_validation_outputs(
    *,
    input_path: Path,
    output_csv: Path,
    output_md: Path,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[list[ValidationRow], dict[str, Any]]:
    rows = load_rows(input_path)
    specs = build_validation_specs(rows, start_date=start_date, end_date=end_date)
    validation_rows = await build_validation_rows(specs)
    summary = summarize_validation_rows(validation_rows)
    write_validation_csv(output_csv, validation_rows)
    output_md.parent.mkdir(parents=True, exist_ok=True)
    output_md.write_text(render_validation_markdown(summary, validation_rows), encoding="utf-8")
    return validation_rows, summary


def build_validation_outputs_sync(
    *,
    input_path: Path,
    output_csv: Path,
    output_md: Path,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[list[ValidationRow], dict[str, Any]]:
    return asyncio.run(
        build_validation_outputs(
            input_path=input_path,
            output_csv=output_csv,
            output_md=output_md,
            start_date=start_date,
            end_date=end_date,
        )
    )
