from __future__ import annotations

import csv
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.models import Bar
from engine.near_miss import compute_forward_returns_from_bars
from engines.options.scanning import infer_option_setup_type

REJECTED_CANDIDATE_REPORT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "logs" / "rejected_candidates_learning.csv"
)
TRADE_EXCURSION_REPORT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "logs" / "trade_excursions_learning.csv"
)

_REJECT_STAGE_KEYS = (
    "gate_blocked",
    "ai_rejected",
    "macro_blocked",
    "contract_blocked",
    "ev_veto_blocked",
)


def _coerce_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _filter_rows_by_timestamp(
    rows: list[dict[str, Any]],
    *,
    timestamp_key: str,
    days: int | None = None,
) -> list[dict[str, Any]]:
    if days is None or days <= 0:
        return rows
    cutoff = datetime.now(UTC) - timedelta(days=days)
    filtered: list[dict[str, Any]] = []
    for row in rows:
        ts = _to_datetime(row.get(timestamp_key))
        if ts is not None and ts >= cutoff:
            filtered.append(row)
    return filtered


def flatten_rejected_candidate_rows(scan_cycles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cycle in scan_cycles:
        metadata = _coerce_dict(cycle.get("metadata"))
        cycle_started_at = _to_datetime(cycle.get("started_at"))
        cycle_started_iso = cycle_started_at.isoformat() if cycle_started_at is not None else None
        for stage_key in _REJECT_STAGE_KEYS:
            items = metadata.get(stage_key, [])
            if not isinstance(items, list):
                continue
            for raw_item in items:
                item = _coerce_dict(raw_item)
                timestamp = str(item.get("signal_time") or cycle_started_iso or "")
                rows.append(
                    {
                        "cycle_id": cycle.get("cycle_id"),
                        "cycle_started_at": cycle_started_iso,
                        "timestamp": timestamp,
                        "stage": str(item.get("stage") or stage_key),
                        "ticker": item.get("ticker"),
                        "direction": item.get("direction"),
                        "option_type": item.get("option_type"),
                        "reason": item.get("reason"),
                        "reason_code": item.get("reason_code"),
                        "setup_type": item.get("setup_type"),
                        "bars_since_event": item.get("bars_since_event"),
                        "spot_price_actual": item.get("snapshot_price"),
                        "entry_intraday_chg": item.get("entry_intraday_chg"),
                        "htf_bias_aligned": item.get("htf_bias_aligned"),
                        "intraday_session_regime": item.get("intraday_session_regime"),
                        "preflight_spread_pct": item.get("preflight_spread_pct"),
                        "preflight_open_interest": item.get("preflight_open_interest"),
                        "preflight_volume": item.get("preflight_volume"),
                        "gate_quote_bid": item.get("gate_quote_bid"),
                        "gate_quote_ask": item.get("gate_quote_ask"),
                        "gate_quote_mid": item.get("gate_quote_mid"),
                        "gate_quote_spread_pct": item.get("gate_quote_spread_pct"),
                        "gate_quote_volume": item.get("gate_quote_volume"),
                        "gate_quote_open_interest": item.get("gate_quote_open_interest"),
                        "gate_quote_delta": item.get("gate_quote_delta"),
                        "gate_quote_gamma": item.get("gate_quote_gamma"),
                        "gate_quote_theta": item.get("gate_quote_theta"),
                        "gate_quote_vega": item.get("gate_quote_vega"),
                        "gate_quote_iv": item.get("gate_quote_iv"),
                        "gate_quote_dte": item.get("gate_quote_dte"),
                        "gate_quote_underlying_price": item.get("gate_quote_underlying_price"),
                        "gate_expected_option_gain_dollars": item.get(
                            "gate_expected_option_gain_dollars"
                        ),
                        "gate_spread_cost_dollars": item.get("gate_spread_cost_dollars"),
                        "gate_ev_proxy": item.get("gate_ev_proxy"),
                        "gate_ev_proxy_ratio": item.get("gate_ev_proxy_ratio"),
                        "conviction": item.get("conviction"),
                        "recommendation": item.get("recommendation"),
                        "key_risk": item.get("key_risk"),
                        "verdict": item.get("verdict"),
                    }
                )
    return rows


async def enrich_rejected_candidate_rows(
    rows: list[dict[str, Any]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("ticker") or "").strip()
        ts = _to_datetime(row.get("timestamp"))
        base_price = _safe_float(row.get("spot_price_actual"))
        if ts is None or not symbol:
            enriched_row = dict(row)
            enriched_row.update(
                {
                    "fwd_5m_return": None,
                    "fwd_15m_return": None,
                    "fwd_30m_return": None,
                }
            )
            enriched.append(enriched_row)
            continue
        bars = await fetch_bars(symbol, "1Min", ts, ts + timedelta(minutes=35), limit=80)
        enriched_row = dict(row)
        enriched_row.update(
            compute_forward_returns_from_bars(
                timestamp=ts,
                base_price=base_price,
                bars=bars,
                bar_minutes=1,
            )
        )
        enriched.append(enriched_row)
    return enriched


def summarize_rejected_candidate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_stage: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    by_reason_code: Counter[str] = Counter()
    by_stage_avg_15m: defaultdict[str, list[float]] = defaultdict(list)
    by_stage_avg_30m: defaultdict[str, list[float]] = defaultdict(list)
    all_15m: list[float] = []
    all_30m: list[float] = []

    for row in rows:
        stage = str(row.get("stage") or "unknown")
        reason = str(row.get("reason") or "unknown")
        reason_code = str(row.get("reason_code") or "unknown")
        by_stage[stage] += 1
        by_reason[reason] += 1
        by_reason_code[reason_code] += 1
        ret_15 = _safe_float(row.get("fwd_15m_return"))
        ret_30 = _safe_float(row.get("fwd_30m_return"))
        if ret_15 is not None:
            by_stage_avg_15m[stage].append(ret_15)
            all_15m.append(ret_15)
        if ret_30 is not None:
            by_stage_avg_30m[stage].append(ret_30)
            all_30m.append(ret_30)

    return {
        "total_rows": len(rows),
        "avg_fwd_15m_return": _mean(all_15m),
        "avg_fwd_30m_return": _mean(all_30m),
        "by_stage": dict(by_stage.most_common()),
        "top_reasons": dict(by_reason.most_common(10)),
        "top_reason_codes": dict(by_reason_code.most_common(10)),
        "by_stage_avg_15m_return": {
            stage: _mean(values) for stage, values in by_stage_avg_15m.items()
        },
        "by_stage_avg_30m_return": {
            stage: _mean(values) for stage, values in by_stage_avg_30m.items()
        },
    }


def render_rejected_candidate_summary(summary: dict[str, Any]) -> str:
    def _fmt_pct(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:.2%}"

    lines = [
        "Rejected Candidate Learning Summary",
        f"Total rows: {summary['total_rows']}",
        f"Avg fwd_15m_return: {_fmt_pct(summary['avg_fwd_15m_return'])}",
        f"Avg fwd_30m_return: {_fmt_pct(summary['avg_fwd_30m_return'])}",
    ]
    if summary.get("by_stage"):
        lines.append("By stage:")
        for stage, count in summary["by_stage"].items():
            avg15 = _fmt_pct(summary["by_stage_avg_15m_return"].get(stage))
            avg30 = _fmt_pct(summary["by_stage_avg_30m_return"].get(stage))
            lines.append(f"  {stage}: {count} rows, avg15={avg15}, avg30={avg30}")
    if summary.get("top_reasons"):
        lines.append("Top reasons:")
        for reason, count in summary["top_reasons"].items():
            lines.append(f"  {count}x {reason}")
    if summary.get("top_reason_codes"):
        lines.append("Top reason codes:")
        for reason_code, count in summary["top_reason_codes"].items():
            lines.append(f"  {count}x {reason_code}")
    return "\n".join(lines)


def load_rejected_candidate_learning_summary(
    *,
    report_path: Path | None = None,
    days: int | None = None,
) -> dict[str, Any]:
    path = report_path or REJECTED_CANDIDATE_REPORT_PATH
    if not path.exists():
        return {}
    with path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return {}
    filtered = _filter_rows_by_timestamp(rows, timestamp_key="timestamp", days=days)
    if not filtered:
        return {}
    return summarize_rejected_candidate_rows(filtered)


def _resolve_trade_base_price(row: dict[str, Any]) -> float | None:
    fingerprint = _coerce_dict(row.get("fingerprint"))
    entry_payload = _coerce_dict(row.get("entry_payload"))
    entry_quote = _coerce_dict(entry_payload.get("quote"))
    signal_context = _coerce_dict(entry_payload.get("signal_context"))

    for candidate in (
        fingerprint.get("snapshot_price"),
        signal_context.get("snapshot_price"),
        entry_quote.get("underlying_price"),
    ):
        base_price = _safe_float(candidate)
        if base_price is not None and base_price > 0:
            return base_price
    return None


def build_trade_excursion_rows(closed_option_trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for trade in closed_option_trades:
        fingerprint = _coerce_dict(trade.get("fingerprint"))
        entry_payload = _coerce_dict(trade.get("entry_payload"))
        entry_quote = _coerce_dict(entry_payload.get("quote"))
        option_economics = _coerce_dict(entry_payload.get("option_economics"))
        signal_context = _coerce_dict(entry_payload.get("signal_context"))
        exit_payload = _coerce_dict(trade.get("exit_payload"))
        bars_since_event = fingerprint.get(
            "bars_since_event", signal_context.get("bars_since_event")
        )
        setup_type = str(
            fingerprint.get("setup_type") or signal_context.get("setup_type") or ""
        ).strip() or infer_option_setup_type(
            is_reversal=bool(trade.get("is_reversal_trade")),
            bars_since_event=bars_since_event,
            break_distance_pct=fingerprint.get("break_distance_pct"),
        )
        entry_time = _to_datetime(trade.get("entry_time"))
        exit_time = _to_datetime(trade.get("exit_time"))
        hold_minutes = None
        if entry_time is not None and exit_time is not None:
            hold_minutes = max(int((exit_time - entry_time).total_seconds() / 60.0), 0)

        rows.append(
            {
                "trade_id": trade.get("trade_id"),
                "ticker": trade.get("ticker"),
                "entry_time": entry_time.isoformat() if entry_time is not None else None,
                "exit_time": exit_time.isoformat() if exit_time is not None else None,
                "option_type": str(trade.get("option_type") or "").upper(),
                "setup_type": setup_type,
                "bars_since_event": bars_since_event,
                "is_reversal_trade": bool(trade.get("is_reversal_trade")),
                "regime": trade.get("regime"),
                "hold_minutes": hold_minutes,
                "actual_pnl": trade.get("actual_pnl"),
                "stop_type_hit": trade.get("stop_type_hit"),
                "exit_mode": exit_payload.get("exit_mode"),
                "spot_price_actual": _resolve_trade_base_price(trade),
                "entry_spread_pct": entry_quote.get("spread_pct"),
                "entry_delta": entry_quote.get("delta"),
                "dte_at_entry": entry_quote.get("dte", trade.get("dte_at_entry")),
                "entry_ev_proxy_ratio": option_economics.get("ev_proxy_ratio"),
            }
        )
    return rows


def compute_trade_excursions_from_bars(
    *,
    entry_time: datetime | str | None,
    exit_time: datetime | str | None,
    base_price: float | None,
    option_type: str | None,
    bars: list[Bar | Any],
    bar_minutes: int = 1,
) -> dict[str, float | int | None]:
    start = _to_datetime(entry_time)
    end = _to_datetime(exit_time)
    if start is None or end is None or base_price is None or base_price <= 0 or end <= start:
        return {
            "trade_mfe_pct": None,
            "trade_mae_pct": None,
            "trade_exit_return_pct": None,
            "underlying_exit_return_pct": None,
            "time_to_mfe_min": None,
            "time_to_mae_min": None,
        }

    sign = -1.0 if str(option_type or "").upper() == "PUT" else 1.0
    observations: list[tuple[datetime, float, float]] = []
    for bar in sorted(bars, key=lambda item: getattr(item, "bar_time", start)):
        ts = getattr(bar, "bar_time", None)
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        bar_end = ts + timedelta(minutes=bar_minutes)
        if bar_end < start:
            continue
        if bar_end > end:
            continue
        raw_return = (float(bar.close) / base_price) - 1.0
        observations.append((bar_end, raw_return, raw_return * sign))

    if not observations:
        return {
            "trade_mfe_pct": None,
            "trade_mae_pct": None,
            "trade_exit_return_pct": None,
            "underlying_exit_return_pct": None,
            "time_to_mfe_min": None,
            "time_to_mae_min": None,
        }

    mfe_time, _, mfe_signed = max(observations, key=lambda item: item[2])
    mae_time, _, mae_signed = min(observations, key=lambda item: item[2])
    exit_time_bar, exit_raw, exit_signed = observations[-1]
    return {
        "trade_mfe_pct": mfe_signed,
        "trade_mae_pct": mae_signed,
        "trade_exit_return_pct": exit_signed,
        "underlying_exit_return_pct": exit_raw,
        "time_to_mfe_min": max(int((mfe_time - start).total_seconds() / 60.0), 0),
        "time_to_mae_min": max(int((mae_time - start).total_seconds() / 60.0), 0),
        "observed_hold_minutes": max(int((exit_time_bar - start).total_seconds() / 60.0), 0),
    }


async def enrich_closed_trade_excursion_rows(
    rows: list[dict[str, Any]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("ticker") or "").strip()
        entry_time = _to_datetime(row.get("entry_time"))
        exit_time = _to_datetime(row.get("exit_time"))
        base_price = _safe_float(row.get("spot_price_actual"))
        if not symbol or entry_time is None or exit_time is None:
            enriched_row = dict(row)
            enriched_row.update(
                {
                    "trade_mfe_pct": None,
                    "trade_mae_pct": None,
                    "trade_exit_return_pct": None,
                    "underlying_exit_return_pct": None,
                    "time_to_mfe_min": None,
                    "time_to_mae_min": None,
                    "observed_hold_minutes": None,
                }
            )
            enriched.append(enriched_row)
            continue

        bars = await fetch_bars(
            symbol, "1Min", entry_time, exit_time + timedelta(minutes=1), limit=2500
        )
        excursions = compute_trade_excursions_from_bars(
            entry_time=entry_time,
            exit_time=exit_time,
            base_price=base_price,
            option_type=str(row.get("option_type") or ""),
            bars=bars,
            bar_minutes=1,
        )
        enriched_row = dict(row)
        enriched_row.update(excursions)
        enriched.append(enriched_row)
    return enriched


def summarize_trade_excursion_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    all_mfe: list[float] = []
    all_mae: list[float] = []
    all_exit: list[float] = []
    by_setup: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)

    for row in rows:
        mfe = _safe_float(row.get("trade_mfe_pct"))
        mae = _safe_float(row.get("trade_mae_pct"))
        exit_ret = _safe_float(row.get("trade_exit_return_pct"))
        if mfe is not None:
            all_mfe.append(mfe)
        if mae is not None:
            all_mae.append(mae)
        if exit_ret is not None:
            all_exit.append(exit_ret)
        by_setup[str(row.get("setup_type") or "unknown")].append(row)

    per_setup: dict[str, dict[str, Any]] = {}
    for setup, setup_rows in by_setup.items():
        setup_mfe = [_safe_float(row.get("trade_mfe_pct")) for row in setup_rows]
        setup_mae = [_safe_float(row.get("trade_mae_pct")) for row in setup_rows]
        setup_exit = [_safe_float(row.get("trade_exit_return_pct")) for row in setup_rows]
        wins = [value for value in setup_exit if value is not None and value > 0.0]
        valid_exits = [value for value in setup_exit if value is not None]
        per_setup[setup] = {
            "count": len(setup_rows),
            "avg_trade_mfe_pct": _mean([value for value in setup_mfe if value is not None]),
            "avg_trade_mae_pct": _mean([value for value in setup_mae if value is not None]),
            "avg_trade_exit_return_pct": _mean(valid_exits),
            "trade_win_rate": (len(wins) / len(valid_exits)) if valid_exits else None,
        }

    return {
        "total_rows": len(rows),
        "avg_trade_mfe_pct": _mean(all_mfe),
        "avg_trade_mae_pct": _mean(all_mae),
        "avg_trade_exit_return_pct": _mean(all_exit),
        "by_setup_type": dict(
            sorted(
                per_setup.items(),
                key=lambda item: (-int(item[1].get("count", 0) or 0), str(item[0])),
            )
        ),
    }


def render_trade_excursion_summary(summary: dict[str, Any]) -> str:
    def _fmt_pct(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:.2%}"

    lines = [
        "Trade Excursion Learning Summary",
        f"Total rows: {summary['total_rows']}",
        f"Avg trade MFE: {_fmt_pct(summary['avg_trade_mfe_pct'])}",
        f"Avg trade MAE: {_fmt_pct(summary['avg_trade_mae_pct'])}",
        f"Avg trade exit return: {_fmt_pct(summary['avg_trade_exit_return_pct'])}",
    ]
    by_setup = summary.get("by_setup_type", {})
    if by_setup:
        lines.append("By setup:")
        for setup, stats in by_setup.items():
            lines.append(
                "  "
                f"{setup}: count={stats['count']}, "
                f"avg_mfe={_fmt_pct(stats['avg_trade_mfe_pct'])}, "
                f"avg_mae={_fmt_pct(stats['avg_trade_mae_pct'])}, "
                f"exit_win_rate={_fmt_pct(stats['trade_win_rate'])}"
            )
    return "\n".join(lines)
