"""
One-off analysis: for each closed trade in the last N days, compute the
peak unrealized gain during holding, compare to realized P&L, and output
round-trip statistics.

Usage:
    python scripts/analyze_exit_quality.py --days 14
    python scripts/analyze_exit_quality.py --days 30 --output data/analysis/exit_quality_custom.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import mean, median
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from db.connection import db
from engines.options.scanning import infer_option_setup_type
from services.options_backtest.alpaca_data import AlpacaHistoricalOptionsLoader

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent / "data" / "analysis"
DEFAULT_OUTPUT_PATH = DEFAULT_OUTPUT_DIR / f"exit_quality_{datetime.now(UTC):%Y%m%d}.csv"
_OCC_OPTION_SYMBOL_RE = re.compile(r"^[A-Z]+\d{6}[CP]\d{8}$")


@dataclass(slots=True)
class TradeExitQuality:
    trade_id: int
    ticker: str
    option_type: str
    strike: float
    expiry: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    contracts: int
    holding_hours: float
    dte_at_entry: int
    realized_pnl_dollars: float
    realized_pnl_pct: float
    peak_gain_pct: float | None
    peak_gain_reached_at: datetime | None
    minutes_to_peak: float | None
    trough_loss_pct: float | None
    round_trip_ratio: float | None
    exit_reason: str
    setup_type: str
    entry_lane: str
    is_fresh: bool
    is_reversal: bool
    occ_symbol: str
    bar_count: int
    bar_data_status: str
    bar_source: str


def _coerce_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if value in {None, ""}:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _safe_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y"}:
            return True
        if normalized in {"false", "0", "no", "n", ""}:
            return False
    return bool(value)


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _normalize_option_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"call", "c"}:
        return "call"
    if text in {"put", "p"}:
        return "put"
    return text or "unknown"


def build_occ_symbol(
    ticker: str,
    expiry_date: date | datetime | str,
    option_type: str,
    strike: float,
) -> str:
    if isinstance(expiry_date, str):
        parsed = _to_datetime(expiry_date)
        if parsed is None:
            expiry_obj = date.fromisoformat(expiry_date)
        else:
            expiry_obj = parsed.date()
    elif isinstance(expiry_date, datetime):
        expiry_obj = expiry_date.date()
    else:
        expiry_obj = expiry_date

    expiry_str = expiry_obj.strftime("%y%m%d")
    normalized_ticker = str(ticker or "").strip().upper().replace(".", "").replace("-", "")
    normalized_type = _normalize_option_type(option_type)
    right = "C" if normalized_type == "call" else "P"
    strike_int = int(round(float(strike) * 1000))
    return f"{normalized_ticker}{expiry_str}{right}{strike_int:08d}"


def _resolve_occ_symbol(row: dict[str, Any], *, strike: float) -> str:
    raw_symbol = str(row.get("option_contract") or "").strip().upper()
    if raw_symbol and _OCC_OPTION_SYMBOL_RE.match(raw_symbol):
        return raw_symbol
    return build_occ_symbol(
        ticker=str(row.get("ticker") or ""),
        expiry_date=row.get("expiry"),
        option_type=str(row.get("option_type") or ""),
        strike=strike,
    )


def _holding_hours(entry_time: datetime, exit_time: datetime) -> float:
    return round(max((exit_time - entry_time).total_seconds() / 3600.0, 0.0), 2)


def _resolve_dte_at_entry(row: dict[str, Any], entry_time: datetime) -> int:
    dte = _safe_int(row.get("dte_at_entry"))
    if dte is not None:
        return dte
    expiry_value = row.get("expiry")
    if isinstance(expiry_value, datetime):
        expiry_date = expiry_value.date()
    elif isinstance(expiry_value, date):
        expiry_date = expiry_value
    elif isinstance(expiry_value, str):
        expiry_date = date.fromisoformat(expiry_value)
    else:
        return 0
    return max((expiry_date - entry_time.date()).days, 0)


def _resolve_setup_type(row: dict[str, Any], fingerprint: dict[str, Any]) -> str:
    setup_type = str(row.get("setup_type") or fingerprint.get("setup_type") or "").strip()
    if setup_type:
        return setup_type

    signal_context = _coerce_dict(fingerprint.get("signal_context"))
    setup_type = str(signal_context.get("setup_type") or "").strip()
    if setup_type:
        return setup_type

    return infer_option_setup_type(
        is_reversal=_safe_bool(row.get("is_reversal") or row.get("is_reversal_trade")),
        bars_since_event=fingerprint.get("bars_since_event"),
        break_distance_pct=fingerprint.get("break_distance_pct"),
        setup_reasons=fingerprint.get("setup_reasons"),
    )


def _resolve_entry_lane(row: dict[str, Any], fingerprint: dict[str, Any]) -> str:
    signal_context = _coerce_dict(fingerprint.get("signal_context"))
    return str(
        row.get("entry_lane")
        or fingerprint.get("entry_lane")
        or signal_context.get("entry_lane")
        or "unknown"
    ).strip()


def _resolve_realized_pnl(row: dict[str, Any], entry_price: float, contracts: int) -> float:
    actual_pnl = _safe_float(row.get("actual_pnl"))
    if actual_pnl is not None:
        return actual_pnl

    exit_price = _safe_float(row.get("exit_price"))
    direction = str(row.get("direction") or "LONG").strip().upper()
    if exit_price is None:
        return 0.0

    multiplier = 1.0 if direction == "LONG" else -1.0
    return round((exit_price - entry_price) * contracts * 100.0 * multiplier, 2)


def _round_trip_ratio(peak_gain_pct: float | None, realized_pnl_pct: float) -> float | None:
    if peak_gain_pct is None or peak_gain_pct <= 0:
        return None

    raw_ratio = (peak_gain_pct - realized_pnl_pct) / peak_gain_pct
    if raw_ratio < -1.0 or raw_ratio > 2.0:
        logger.warning(
            "Round-trip ratio out of bounds before clipping: peak=%.4f realized=%.4f ratio=%.4f",
            peak_gain_pct,
            realized_pnl_pct,
            raw_ratio,
        )
    return max(-1.0, min(2.0, raw_ratio))


def _bar_timestamp(bar: Any) -> datetime | None:
    ts = getattr(bar, "timestamp", None) or getattr(bar, "bar_time", None)
    return _to_datetime(ts)


def _bar_is_fully_within_window(
    bar: Any,
    *,
    entry_time: datetime,
    exit_time: datetime,
    timeframe_minutes: int = 5,
) -> bool:
    ts = _bar_timestamp(bar)
    if ts is None:
        return False
    bar_end = ts + timedelta(minutes=timeframe_minutes)
    return ts >= entry_time and bar_end <= exit_time


async def _load_closed_trades(days: int) -> list[dict[str, Any]]:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    rows = await db.fetch(
        """
        SELECT
            t.trade_id,
            i.ticker,
            t.direction,
            t.option_type,
            t.strike,
            t.expiry,
            t.entry_time,
            t.exit_time,
            t.entry_price,
            t.exit_price,
            t.contracts,
            t.dte_at_entry,
            t.actual_pnl,
            t.stop_type_hit,
            t.option_contract,
            t.is_reversal_trade,
            t.fingerprint,
            COALESCE(t.fingerprint->>'setup_type', '') AS setup_type,
            COALESCE(t.fingerprint->>'entry_lane', '') AS entry_lane,
            COALESCE(t.fingerprint->>'is_reversal_trade', '') AS is_reversal,
            exit_attempt.reason AS exit_reason
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        LEFT JOIN LATERAL (
            SELECT oa.reason
            FROM order_attempts oa
            WHERE oa.trade_id = t.trade_id
              AND oa.asset_class = 'option'
              AND oa.action = 'exit'
            ORDER BY oa.created_at DESC
            LIMIT 1
        ) exit_attempt ON TRUE
        WHERE t.status = 'closed'
          AND t.exit_time IS NOT NULL
          AND t.exit_time >= $1
          AND COALESCE(LOWER(t.option_type), '') != 'stk'
        ORDER BY t.entry_time ASC
        """,
        cutoff,
    )
    return [dict(row) for row in rows]


async def _fetch_option_bars(
    occ_symbol: str,
    entry_time: datetime,
    exit_time: datetime,
    *,
    loader: AlpacaHistoricalOptionsLoader,
) -> tuple[list[Any], str, str]:
    if exit_time <= entry_time:
        return [], "invalid_window", "none"

    try:
        bars = await loader.fetch_historical_bars(
            symbols=[occ_symbol],
            start=entry_time,
            end=exit_time,
            timeframe="5Min",
            limit=10000,
        )
        if bars:
            return bars, "ok", "alpaca_options_loader"
        return [], "missing", "alpaca_options_loader"
    except Exception as exc:
        logger.warning("Option-bar loader failed for %s: %s", occ_symbol, exc)

    try:
        bars = await execution_broker.get_bars(
            occ_symbol,
            "5Min",
            entry_time,
            exit_time,
            limit=10000,
        )
        if bars:
            return bars, "ok", f"{execution_broker.__class__.__name__}.get_bars"
        return [], "missing", f"{execution_broker.__class__.__name__}.get_bars"
    except Exception as exc:
        logger.warning("Broker get_bars failed for %s: %s", occ_symbol, exc)
        return [], "error", "unavailable"


def _compute_excursion_metrics(
    bars: list[Any],
    *,
    entry_price: float,
    entry_time: datetime,
    exit_time: datetime,
) -> tuple[float | None, datetime | None, float | None, float | None]:
    if not bars or entry_price <= 0:
        return None, None, None, None

    peak_gain_pct: float | None = None
    peak_gain_reached_at: datetime | None = None
    trough_loss_pct: float | None = None

    for bar in sorted(bars, key=lambda item: _bar_timestamp(item) or entry_time):
        ts = _bar_timestamp(bar)
        if ts is None or not _bar_is_fully_within_window(
            bar,
            entry_time=entry_time,
            exit_time=exit_time,
        ):
            continue
        gain_pct = (float(getattr(bar, "high", 0.0)) - entry_price) / entry_price
        loss_pct = (float(getattr(bar, "low", 0.0)) - entry_price) / entry_price

        if peak_gain_pct is None or gain_pct > peak_gain_pct:
            peak_gain_pct = gain_pct
            peak_gain_reached_at = ts

        if trough_loss_pct is None or loss_pct < trough_loss_pct:
            trough_loss_pct = loss_pct

    if peak_gain_reached_at is None:
        return None, None, None, trough_loss_pct

    minutes_to_peak = max((peak_gain_reached_at - entry_time).total_seconds() / 60.0, 0.0)
    return peak_gain_pct, peak_gain_reached_at, round(minutes_to_peak, 2), trough_loss_pct


def _serialize_trade(row: TradeExitQuality) -> dict[str, Any]:
    payload = asdict(row)
    for key in ("entry_time", "exit_time", "peak_gain_reached_at"):
        value = payload.get(key)
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
    return payload


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1%}"


def _fmt_float(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _fraction(rows: list[TradeExitQuality], predicate) -> float | None:
    if not rows:
        return None
    return sum(1 for row in rows if predicate(row)) / len(rows)


def _threshold_fraction(rows: list[TradeExitQuality], threshold: float) -> float | None:
    eligible = [row for row in rows if row.peak_gain_pct is not None]
    if not eligible:
        return None
    return sum(1 for row in eligible if (row.peak_gain_pct or 0.0) >= threshold) / len(eligible)


def _print_summary(
    rows: list[TradeExitQuality], *, warnings_missing_bars: int, warnings_errors: int
) -> None:
    if not rows:
        print("No closed option trades found for this window.")
        return

    with_bars = [row for row in rows if row.peak_gain_pct is not None]
    with_positive_peak = [row for row in with_bars if (row.peak_gain_pct or 0.0) > 0]
    meaningful_peak_rows = [row for row in with_bars if (row.peak_gain_pct or 0.0) >= 0.10]
    painful_candidates = list(meaningful_peak_rows)

    peak_values = [row.peak_gain_pct for row in with_bars if row.peak_gain_pct is not None]
    realized_values = [row.realized_pnl_pct for row in rows]
    round_trip_values = [
        row.round_trip_ratio for row in meaningful_peak_rows if row.round_trip_ratio is not None
    ]
    holding_values = [row.holding_hours for row in rows]
    minutes_to_peak_values = [
        row.minutes_to_peak for row in with_positive_peak if row.minutes_to_peak is not None
    ]

    print("Exit Quality Summary")
    print(f"Trades analyzed: {len(rows)}")
    print(f"Trades with bar data: {len(with_bars)} " f"({len(with_bars) / len(rows):.1%})")
    print(f"Missing-bar warnings: {warnings_missing_bars}")
    print(f"Bar-fetch errors: {warnings_errors}")
    print(
        f"Holding hours: mean={_fmt_float(mean(holding_values))} "
        f"median={_fmt_float(median(holding_values))}"
    )
    print(
        f"Realized return: mean={_fmt_pct(mean(realized_values))} "
        f"median={_fmt_pct(median(realized_values))}"
    )
    if peak_values:
        print(
            f"Peak unrealized gain: mean={_fmt_pct(mean(peak_values))} "
            f"median={_fmt_pct(median(peak_values))}"
        )
    if with_bars:
        print(
            f"Meaningful winners (peak >= 10%): {len(meaningful_peak_rows)} "
            f"({len(meaningful_peak_rows) / len(with_bars):.1%} of bar-covered trades)"
        )
    if minutes_to_peak_values:
        print(
            f"Minutes to peak: mean={_fmt_float(mean(minutes_to_peak_values))} "
            f"median={_fmt_float(median(minutes_to_peak_values))}"
        )
    if round_trip_values:
        print(
            f"Round-trip ratio on meaningful winners: mean={_fmt_float(mean(round_trip_values))} "
            f"median={_fmt_float(median(round_trip_values))}"
        )

    print("")
    print("Peak gain thresholds")
    for threshold in (0.10, 0.15, 0.20, 0.25, 0.30):
        print(f"Reached >= {threshold:.0%}: {_fmt_pct(_threshold_fraction(rows, threshold))}")

    print("")
    print("Giveback severity among trades that reached at least +10%")
    print(f"Count: {len(painful_candidates)}")
    print(
        f"Realized <= 0: {_fmt_pct(_fraction(painful_candidates, lambda row: row.realized_pnl_pct <= 0.0))}"
    )
    print(
        f"Round-trip >= 50%: {_fmt_pct(_fraction(painful_candidates, lambda row: (row.round_trip_ratio or 0.0) >= 0.50))}"
    )
    print(
        f"Round-trip >= 75%: {_fmt_pct(_fraction(painful_candidates, lambda row: (row.round_trip_ratio or 0.0) >= 0.75))}"
    )
    print(
        f"Round-trip >= 90%: {_fmt_pct(_fraction(painful_candidates, lambda row: (row.round_trip_ratio or 0.0) >= 0.90))}"
    )

    fresh_rows = [row for row in rows if row.is_fresh]
    carry_rows = [row for row in rows if not row.is_fresh]
    fresh_meaningful_round_trips = [
        row.round_trip_ratio
        for row in fresh_rows
        if row.round_trip_ratio is not None and (row.peak_gain_pct or 0.0) >= 0.10
    ]
    carry_meaningful_round_trips = [
        row.round_trip_ratio
        for row in carry_rows
        if row.round_trip_ratio is not None and (row.peak_gain_pct or 0.0) >= 0.10
    ]
    print("")
    print("Fresh vs carry")
    print(
        f"Fresh trades: {len(fresh_rows)} "
        f"avg_realized={_fmt_pct(mean([row.realized_pnl_pct for row in fresh_rows]) if fresh_rows else None)} "
        f"avg_round_trip={_fmt_float(mean(fresh_meaningful_round_trips) if fresh_meaningful_round_trips else None)}"
    )
    print(
        f"Carry trades: {len(carry_rows)} "
        f"avg_realized={_fmt_pct(mean([row.realized_pnl_pct for row in carry_rows]) if carry_rows else None)} "
        f"avg_round_trip={_fmt_float(mean(carry_meaningful_round_trips) if carry_meaningful_round_trips else None)}"
    )

    print("")
    print("Most painful round-trips")
    painful_sorted = sorted(
        painful_candidates,
        key=lambda row: (
            -((row.peak_gain_pct or 0.0) - row.realized_pnl_pct),
            -(row.round_trip_ratio or 0.0),
            -(row.peak_gain_pct or 0.0),
        ),
    )[:10]
    if not painful_sorted:
        print("No qualifying trades.")
        return

    for idx, row in enumerate(painful_sorted, start=1):
        giveback_pct = (row.peak_gain_pct or 0.0) - row.realized_pnl_pct
        freshness = "fresh" if row.is_fresh else "carry"
        print(
            f"{idx}. trade_id={row.trade_id} {row.ticker} {row.option_type.upper()} "
            f"peak={_fmt_pct(row.peak_gain_pct)} realized={_fmt_pct(row.realized_pnl_pct)} "
            f"giveback={_fmt_pct(giveback_pct)} rt={_fmt_float(row.round_trip_ratio)} "
            f"hold={_fmt_float(row.holding_hours)}h to_peak={_fmt_float(row.minutes_to_peak)}m "
            f"dte={row.dte_at_entry} {freshness} exit={row.exit_reason or 'unknown'} "
            f"setup={row.setup_type or 'unknown'} lane={row.entry_lane or 'unknown'}"
        )


async def main(days: int, output_path: Path) -> None:
    loader = AlpacaHistoricalOptionsLoader()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    await db.init()
    try:
        raw_trades = await _load_closed_trades(days)
    finally:
        await db.close()

    if not raw_trades:
        print("No closed option trades found for this window.")
        return

    warning_missing_bars = 0
    warning_errors = 0
    analyzed_rows: list[TradeExitQuality] = []

    for idx, row in enumerate(raw_trades, start=1):
        entry_time = _to_datetime(row.get("entry_time"))
        exit_time = _to_datetime(row.get("exit_time"))
        if entry_time is None or exit_time is None:
            logger.warning("Skipping trade %s due to missing timestamps", row.get("trade_id"))
            continue

        fingerprint = _coerce_dict(row.get("fingerprint"))
        entry_price = float(_safe_float(row.get("entry_price")) or 0.0)
        exit_price = float(_safe_float(row.get("exit_price")) or 0.0)
        strike = float(_safe_float(row.get("strike")) or 0.0)
        contracts = abs(int(_safe_int(row.get("contracts")) or 0))
        if entry_price <= 0 or contracts <= 0:
            logger.warning(
                "Skipping trade %s due to invalid entry_price=%s contracts=%s",
                row.get("trade_id"),
                row.get("entry_price"),
                row.get("contracts"),
            )
            continue

        occ_symbol = _resolve_occ_symbol(row, strike=strike)

        bars, bar_data_status, bar_source = await _fetch_option_bars(
            occ_symbol,
            entry_time,
            exit_time,
            loader=loader,
        )
        if bar_data_status == "missing":
            warning_missing_bars += 1
        elif bar_data_status == "error":
            warning_errors += 1

        peak_gain_pct, peak_gain_reached_at, minutes_to_peak, trough_loss_pct = (
            _compute_excursion_metrics(
                bars,
                entry_price=entry_price,
                entry_time=entry_time,
                exit_time=exit_time,
            )
        )

        realized_pnl_dollars = _resolve_realized_pnl(row, entry_price, contracts)
        entry_premium_dollars = entry_price * contracts * 100.0
        realized_pnl_pct = (
            (realized_pnl_dollars / entry_premium_dollars) if entry_premium_dollars > 0 else 0.0
        )
        round_trip_ratio = _round_trip_ratio(peak_gain_pct, realized_pnl_pct)

        trade_row = TradeExitQuality(
            trade_id=int(row["trade_id"]),
            ticker=str(row.get("ticker") or ""),
            option_type=_normalize_option_type(row.get("option_type")),
            strike=strike,
            expiry=(
                row["expiry"].isoformat()
                if isinstance(row.get("expiry"), date | datetime)
                else str(row.get("expiry") or "")
            ),
            entry_time=entry_time,
            exit_time=exit_time,
            entry_price=entry_price,
            exit_price=exit_price,
            contracts=contracts,
            holding_hours=_holding_hours(entry_time, exit_time),
            dte_at_entry=_resolve_dte_at_entry(row, entry_time),
            realized_pnl_dollars=round(realized_pnl_dollars, 2),
            realized_pnl_pct=round(realized_pnl_pct, 6),
            peak_gain_pct=(round(peak_gain_pct, 6) if peak_gain_pct is not None else None),
            peak_gain_reached_at=peak_gain_reached_at,
            minutes_to_peak=minutes_to_peak,
            trough_loss_pct=(round(trough_loss_pct, 6) if trough_loss_pct is not None else None),
            round_trip_ratio=(round(round_trip_ratio, 6) if round_trip_ratio is not None else None),
            exit_reason=str(row.get("exit_reason") or row.get("stop_type_hit") or "").strip(),
            setup_type=_resolve_setup_type(row, fingerprint),
            entry_lane=_resolve_entry_lane(row, fingerprint),
            is_fresh=entry_time.date() == exit_time.date(),
            is_reversal=_safe_bool(row.get("is_reversal") or row.get("is_reversal_trade")),
            occ_symbol=occ_symbol,
            bar_count=len(bars),
            bar_data_status=bar_data_status,
            bar_source=bar_source,
        )
        analyzed_rows.append(trade_row)

        if idx % 25 == 0 or idx == len(raw_trades):
            logger.info("Processed %s/%s trades", idx, len(raw_trades))

    if not analyzed_rows:
        print("No analyzable closed option trades found.")
        return

    serialized_rows = [_serialize_trade(row) for row in analyzed_rows]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(serialized_rows[0].keys()))
        writer.writeheader()
        writer.writerows(serialized_rows)

    print(f"Wrote {len(serialized_rows)} rows to {output_path}")
    _print_summary(
        analyzed_rows,
        warnings_missing_bars=warning_missing_bars,
        warnings_errors=warning_errors,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Analyze recent closed option trades for peak unrealized gains, realized exits, "
            "and round-trip giveback quality."
        )
    )
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="CSV output path",
    )
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args()
    asyncio.run(main(days=args.days, output_path=Path(args.output)))
