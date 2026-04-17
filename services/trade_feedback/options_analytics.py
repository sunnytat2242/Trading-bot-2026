from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median
from typing import Any

from engines.options.scanning import infer_option_setup_type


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
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    return bool(value)


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _average(values: list[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


def _expectancy(pnls: list[float]) -> float:
    if not pnls:
        return 0.0
    winners = [pnl for pnl in pnls if pnl > 0]
    losers = [pnl for pnl in pnls if pnl < 0]
    win_rate = len(winners) / len(pnls)
    avg_win = _average(winners)
    avg_loss_abs = abs(_average(losers)) if losers else 0.0
    return (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss_abs)


def _bucket_bars_since_event(value: Any) -> str:
    try:
        bse = int(value)
    except (TypeError, ValueError):
        return "unknown"
    if bse < 0:
        return "unknown"
    if bse == 0:
        return "0"
    if bse == 1:
        return "1"
    if bse <= 4:
        return "2-4"
    return "5+"


def _bucket_dte(value: Any) -> str:
    dte = _safe_float(value)
    if dte is None:
        return "unknown"
    if dte <= 7:
        return "<=7"
    if dte <= 14:
        return "8-14"
    if dte <= 21:
        return "15-21"
    return "22+"


def _bucket_delta(value: Any) -> str:
    delta = abs(_safe_float(value) or 0.0)
    if delta <= 0.0:
        return "unknown"
    if delta < 0.35:
        return "<0.35"
    if delta <= 0.45:
        return "0.35-0.45"
    return ">0.45"


def _bucket_ev_ratio(value: Any) -> str:
    ev_ratio = _safe_float(value)
    if ev_ratio is None:
        return "unknown"
    if ev_ratio < 0.0:
        return "negative"
    if ev_ratio < 0.05:
        return "0-5%"
    if ev_ratio < 0.15:
        return "5-15%"
    return "15%+"


def _bucket_spread(value: Any) -> str:
    spread = _safe_float(value)
    if spread is None:
        return "unknown"
    if spread <= 0.05:
        return "tight"
    if spread <= 0.10:
        return "tradable"
    return "wide"


def _infer_exit_mode(reason: Any) -> str:
    text = str(reason or "").lower()
    if any(
        marker in text
        for marker in (
            "take_profit",
            "profit_trim",
            "post_trim_giveback",
            "trim",
            "runner",
        )
    ):
        return "profit_harvest_exit"
    if any(
        marker in text
        for marker in (
            "stop_loss",
            "kill",
            "stale_option_quote",
            "remaining_dte_floor",
            "earnings_proximity",
            "forced",
        )
    ):
        return "urgent_risk_exit"
    return "normal_exit"


def _trade_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pnls = [
        float(row["actual_pnl"]) for row in rows if _safe_float(row.get("actual_pnl")) is not None
    ]
    holds = [
        float(row["hold_hours"]) for row in rows if _safe_float(row.get("hold_hours")) is not None
    ]
    winners = [pnl for pnl in pnls if pnl > 0]
    return {
        "trade_count": len(rows),
        "win_rate": (len(winners) / len(rows)) if rows else 0.0,
        "average_pnl": _average(pnls),
        "median_pnl": float(median(pnls)) if pnls else 0.0,
        "expectancy": _expectancy(pnls),
        "average_hold_hours": _average(holds),
    }


def _sort_grouped_stats(groups: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    ordered_items = sorted(
        groups.items(),
        key=lambda item: (-int(item[1].get("trade_count", 0) or 0), str(item[0])),
    )
    return dict(ordered_items)


def _resolve_freshness_path(row: dict[str, Any]) -> str:
    fingerprint = _coerce_dict(row.get("fingerprint"))
    flow_override_used = str(fingerprint.get("flow_primary_override_used") or "").strip().lower()

    if bool(fingerprint.get("core_intraday_structure_override_used")):
        return "core_intraday_structure_override"
    if flow_override_used == "minervini+freshness":
        return "stacked_flow_freshness_override"
    if flow_override_used == "freshness":
        return "flow_freshness_override"
    if bool(fingerprint.get("recovery_breakout_confirmed")):
        return "recovery_breakout"
    if bool(fingerprint.get("macro_momentum_continuation_exception_used")):
        return "macro_momentum_continuation"
    return "ordinary_freshness_pass"


def summarize_freshness_path_performance(
    closed_option_trades: list[dict[str, Any]],
) -> dict[str, Any]:
    if not closed_option_trades:
        return {
            "trade_count": 0,
            "by_freshness_path": {},
            "override_vs_ordinary": {},
        }

    by_path: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    override_vs_ordinary: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)

    for row in closed_option_trades:
        path = _resolve_freshness_path(row)
        enriched_row = dict(row)
        enriched_row["freshness_path"] = path
        by_path[path].append(enriched_row)
        bucket = "ordinary_freshness_pass" if path == "ordinary_freshness_pass" else "override_path"
        override_vs_ordinary[bucket].append(enriched_row)

    return {
        "trade_count": len(closed_option_trades),
        "by_freshness_path": _sort_grouped_stats(
            {path: _trade_stats(rows) for path, rows in by_path.items()}
        ),
        "override_vs_ordinary": _sort_grouped_stats(
            {bucket: _trade_stats(rows) for bucket, rows in override_vs_ordinary.items()}
        ),
    }


def summarize_option_profitability(closed_option_trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not closed_option_trades:
        return {
            "trade_count": 0,
            "by_setup_type": {},
            "by_bars_since_event_bucket": {},
            "by_dte_bucket": {},
            "by_delta_bucket": {},
            "by_ev_bucket": {},
            "by_spread_bucket": {},
            "by_exit_mode": {},
            "by_htf_alignment": {},
        }

    prepared_rows: list[dict[str, Any]] = []
    for row in closed_option_trades:
        fingerprint = _coerce_dict(row.get("fingerprint"))
        entry_payload = _coerce_dict(row.get("entry_payload"))
        exit_payload = _coerce_dict(row.get("exit_payload"))
        entry_quote = _coerce_dict(entry_payload.get("quote"))
        option_economics = _coerce_dict(entry_payload.get("option_economics"))
        signal_context = _coerce_dict(entry_payload.get("signal_context"))

        setup_type = str(
            fingerprint.get("setup_type") or signal_context.get("setup_type") or ""
        ).strip() or infer_option_setup_type(
            is_reversal=bool(row.get("is_reversal_trade")),
            bars_since_event=fingerprint.get("bars_since_event"),
            break_distance_pct=fingerprint.get("break_distance_pct"),
        )
        bars_since_event = fingerprint.get(
            "bars_since_event",
            signal_context.get("bars_since_event"),
        )
        dte_value = entry_quote.get("dte", row.get("dte_at_entry"))
        delta_value = entry_quote.get("delta")
        ev_ratio_value = option_economics.get("ev_proxy_ratio")
        spread_value = entry_quote.get("spread_pct", option_economics.get("spread_tax"))
        exit_mode = str(exit_payload.get("exit_mode") or "").strip() or _infer_exit_mode(
            exit_payload.get("reason") or row.get("stop_type_hit")
        )
        htf_alignment = _safe_bool(
            fingerprint.get("htf_bias_aligned", signal_context.get("htf_bias_aligned"))
        )
        entry_time = _to_datetime(row.get("entry_time"))
        exit_time = _to_datetime(row.get("exit_time"))
        hold_hours = (
            max((exit_time - entry_time).total_seconds() / 3600.0, 0.0)
            if entry_time is not None and exit_time is not None
            else None
        )
        actual_pnl = _safe_float(row.get("actual_pnl")) or 0.0

        prepared_rows.append(
            {
                "setup_type": setup_type,
                "bars_since_event_bucket": _bucket_bars_since_event(bars_since_event),
                "dte_bucket": _bucket_dte(dte_value),
                "delta_bucket": _bucket_delta(delta_value),
                "ev_bucket": _bucket_ev_ratio(ev_ratio_value),
                "spread_bucket": _bucket_spread(spread_value),
                "exit_mode": exit_mode,
                "htf_alignment": (
                    "aligned"
                    if htf_alignment is True
                    else "misaligned"
                    if htf_alignment is False
                    else "unknown"
                ),
                "actual_pnl": actual_pnl,
                "hold_hours": hold_hours,
            }
        )

    grouped_dimensions = {
        "by_setup_type": defaultdict(list),
        "by_bars_since_event_bucket": defaultdict(list),
        "by_dte_bucket": defaultdict(list),
        "by_delta_bucket": defaultdict(list),
        "by_ev_bucket": defaultdict(list),
        "by_spread_bucket": defaultdict(list),
        "by_exit_mode": defaultdict(list),
        "by_htf_alignment": defaultdict(list),
    }
    for row in prepared_rows:
        grouped_dimensions["by_setup_type"][row["setup_type"]].append(row)
        grouped_dimensions["by_bars_since_event_bucket"][row["bars_since_event_bucket"]].append(row)
        grouped_dimensions["by_dte_bucket"][row["dte_bucket"]].append(row)
        grouped_dimensions["by_delta_bucket"][row["delta_bucket"]].append(row)
        grouped_dimensions["by_ev_bucket"][row["ev_bucket"]].append(row)
        grouped_dimensions["by_spread_bucket"][row["spread_bucket"]].append(row)
        grouped_dimensions["by_exit_mode"][row["exit_mode"]].append(row)
        grouped_dimensions["by_htf_alignment"][row["htf_alignment"]].append(row)

    summary: dict[str, Any] = {"trade_count": len(prepared_rows)}
    for key, groups in grouped_dimensions.items():
        summary[key] = _sort_grouped_stats(
            {bucket: _trade_stats(bucket_rows) for bucket, bucket_rows in groups.items()}
        )
    return summary


def summarize_trade_funnel(scan_cycles: list[dict[str, Any]]) -> dict[str, Any]:
    totals = {
        "candidates_found": 0,
        "passed_signal_gate": 0,
        "passed_macro_filter": 0,
        "passed_contract_filter": 0,
        "passed_portfolio_risk": 0,
        "passed_ev_veto": 0,
        "executed": 0,
    }
    for cycle in scan_cycles:
        metadata = _coerce_dict(cycle.get("metadata"))
        funnel = _coerce_dict(metadata.get("funnel_counts"))
        totals["candidates_found"] += int(
            funnel.get(
                "candidates_found", metadata.get("merged_count", cycle.get("scanner_count", 0))
            )
            or 0
        )
        totals["passed_signal_gate"] += int(
            funnel.get("passed_signal_gate", cycle.get("gate_pass_count", 0)) or 0
        )
        totals["passed_macro_filter"] += int(
            funnel.get("passed_macro_filter", cycle.get("macro_pass_count", 0)) or 0
        )
        totals["passed_contract_filter"] += int(funnel.get("passed_contract_filter", 0) or 0)
        totals["passed_portfolio_risk"] += int(funnel.get("passed_portfolio_risk", 0) or 0)
        totals["passed_ev_veto"] += int(funnel.get("passed_ev_veto", 0) or 0)
        totals["executed"] += int(
            funnel.get("executed", cycle.get("trades_executed_count", 0)) or 0
        )

    candidates = totals["candidates_found"]
    return {
        "cycles": len(scan_cycles),
        "counts": totals,
        "conversion": {
            stage: (count / candidates) if candidates else 0.0
            for stage, count in totals.items()
            if stage != "candidates_found"
        },
    }


def summarize_hard_block_audit(scan_cycles: list[dict[str, Any]]) -> dict[str, Any]:
    by_category: Counter[str] = Counter()
    by_stage: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    by_reason_code: Counter[str] = Counter()

    for cycle in scan_cycles:
        metadata = _coerce_dict(cycle.get("metadata"))
        audit = _coerce_dict(metadata.get("hard_block_audit"))
        for key, value in _coerce_dict(audit.get("by_category")).items():
            by_category[str(key)] += int(value or 0)
        for key, value in _coerce_dict(audit.get("by_stage")).items():
            by_stage[str(key)] += int(value or 0)
        for key, value in _coerce_dict(audit.get("by_reason")).items():
            by_reason[str(key)] += int(value or 0)
        for key, value in _coerce_dict(audit.get("by_reason_code")).items():
            by_reason_code[str(key)] += int(value or 0)

    total_blocks = sum(by_reason.values())
    return {
        "total_blocks": total_blocks,
        "by_category": dict(by_category.most_common()),
        "by_stage": dict(by_stage.most_common()),
        "top_reasons": dict(by_reason.most_common(10)),
        "top_reason_codes": dict(by_reason_code.most_common(10)),
    }


def summarize_option_exit_quality(option_exit_attempts: list[dict[str, Any]]) -> dict[str, Any]:
    if not option_exit_attempts:
        return {"attempt_count": 0, "by_exit_mode": {}, "by_mode_and_spread_bucket": {}}

    by_mode: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    by_mode_spread: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)

    for row in option_exit_attempts:
        payload = _coerce_dict(row.get("payload"))
        exit_mode = str(payload.get("exit_mode") or "").strip() or _infer_exit_mode(
            row.get("reason")
        )
        spread_bucket = str(payload.get("spread_bucket") or "unknown")
        reference_price = _safe_float(
            payload.get("initial_exit_price_target", row.get("limit_price"))
        )
        fill_price = _safe_float(row.get("fill_price"))
        fill_quality = (
            ((fill_price - reference_price) / reference_price)
            if reference_price and reference_price > 0 and fill_price is not None
            else None
        )
        retry_count = int(payload.get("retry_count", 0) or 0)
        timeout_count = int(payload.get("timeout_count", 0) or 0)
        escalated = bool(payload.get("escalated", False))
        slippage = _safe_float(payload.get("slippage"))
        actual_pnl = _safe_float(row.get("actual_pnl"))

        prepared = {
            "trade_id": row.get("trade_id"),
            "fill_quality": fill_quality,
            "retry_count": retry_count,
            "timeout_count": timeout_count,
            "escalated": escalated,
            "slippage": slippage,
            "actual_pnl": actual_pnl,
        }
        by_mode[exit_mode].append(prepared)
        by_mode_spread[f"{exit_mode}|{spread_bucket}"].append(prepared)

    def _exit_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        fill_quality = [
            float(row["fill_quality"])
            for row in rows
            if _safe_float(row.get("fill_quality")) is not None
        ]
        slippages = [
            float(row["slippage"]) for row in rows if _safe_float(row.get("slippage")) is not None
        ]
        pnls = [
            float(row["actual_pnl"])
            for row in rows
            if _safe_float(row.get("actual_pnl")) is not None
        ]
        unique_trades = {row.get("trade_id") for row in rows if row.get("trade_id") is not None}
        return {
            "trade_count": len(unique_trades),
            "attempt_count": len(rows),
            "average_fill_quality_vs_reference": _average(fill_quality),
            "timeout_rate": (sum(1 for row in rows if int(row["timeout_count"]) > 0) / len(rows))
            if rows
            else 0.0,
            "retry_rate": (sum(1 for row in rows if int(row["retry_count"]) > 0) / len(rows))
            if rows
            else 0.0,
            "average_realized_pnl": _average(pnls),
            "average_slippage": _average(slippages),
            "escalated_pct": (sum(1 for row in rows if row["escalated"]) / len(rows))
            if rows
            else 0.0,
        }

    return {
        "attempt_count": len(option_exit_attempts),
        "by_exit_mode": _sort_grouped_stats(
            {bucket: _exit_stats(rows) for bucket, rows in by_mode.items()}
        ),
        "by_mode_and_spread_bucket": _sort_grouped_stats(
            {bucket: _exit_stats(rows) for bucket, rows in by_mode_spread.items()}
        ),
    }
