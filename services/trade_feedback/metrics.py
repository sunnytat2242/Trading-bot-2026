from __future__ import annotations

from collections import Counter
from typing import Any

from services.trade_feedback.options_analytics import (
    summarize_freshness_path_performance,
    summarize_hard_block_audit,
    summarize_option_exit_quality,
    summarize_option_profitability,
    summarize_trade_funnel,
)


def normalize_order_reason(reason: str | None) -> str:
    text = (reason or "").strip().lower()
    if not text:
        return "unknown"
    if "fill timeout" in text:
        return "fill_timeout"
    if "illiquidity threshold" in text or "too illiquid" in text:
        return "illiquidity_block"
    if "execution error" in text:
        return "execution_error"
    if "broker rejected" in text or "rejected" in text:
        return "broker_rejected"
    if "filled_after_retry" in text or "retry" in text:
        return "filled_after_retry"
    if "filled" == text:
        return "filled"
    return "other"


def summarize_trades(trades: list[dict[str, Any]], daily_state: dict[str, Any]) -> dict[str, Any]:
    open_trades = [t for t in trades if (t.get("status") or "").lower() == "open"]
    closed_trades = [t for t in trades if (t.get("status") or "").lower() == "closed"]
    winners = [t for t in closed_trades if (t.get("actual_pnl") or 0) > 0]
    losers = [t for t in closed_trades if (t.get("actual_pnl") or 0) < 0]

    gross_profit = sum(float(t.get("actual_pnl") or 0) for t in winners)
    gross_loss = sum(float(t.get("actual_pnl") or 0) for t in losers)
    total_closed = len(closed_trades)
    win_rate = (len(winners) / total_closed) if total_closed else 0.0
    avg_win = (gross_profit / len(winners)) if winners else 0.0
    avg_loss_abs = (abs(gross_loss) / len(losers)) if losers else 0.0
    expectancy = (win_rate * avg_win) - ((1 - win_rate) * avg_loss_abs) if total_closed else 0.0
    regime_counter = Counter((t.get("regime") or "unknown") for t in trades)
    ticker_counter = Counter((t.get("ticker") or "unknown") for t in trades)

    return {
        "total_trades": len(trades),
        "open_trades": len(open_trades),
        "closed_trades": total_closed,
        "winners": len(winners),
        "losers": len(losers),
        "win_rate": win_rate,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "net_realized_pnl": float(
            daily_state.get("realized_pnl")
            or sum(float(t.get("actual_pnl") or 0) for t in closed_trades)
        ),
        "net_unrealized_pnl": float(daily_state.get("unrealized_pnl") or 0),
        "expectancy": expectancy,
        "by_regime": dict(regime_counter.most_common()),
        "by_ticker": dict(ticker_counter.most_common()),
    }


def summarize_order_attempts(order_attempts: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(order_attempts)
    status_counts = Counter((a.get("status") or "unknown").lower() for a in order_attempts)
    cancelled = status_counts.get("cancelled", 0)
    filled = status_counts.get("filled", 0)
    rejected = status_counts.get("rejected", 0)
    failed = status_counts.get("failed", 0)

    cancel_reasons = Counter()
    normalized_reasons = Counter()
    by_ticker = Counter()
    for attempt in order_attempts:
        status = (attempt.get("status") or "").lower()
        by_ticker[(attempt.get("ticker") or "unknown")] += 1
        if status in {"cancelled", "failed", "rejected"}:
            reason = (attempt.get("reason") or "unknown").strip() or "unknown"
            cancel_reasons[reason] += 1
            normalized_reasons[normalize_order_reason(reason)] += 1
        elif status == "filled":
            normalized_reasons[normalize_order_reason(attempt.get("reason"))] += 1

    return {
        "total_attempts": total,
        "filled": filled,
        "cancelled": cancelled,
        "rejected": rejected,
        "failed": failed,
        "fill_rate": (filled / total) if total else 0.0,
        "cancel_rate": (cancelled / total) if total else 0.0,
        "reject_rate": (rejected / total) if total else 0.0,
        "failure_reasons": dict(cancel_reasons.most_common()),
        "normalized_reasons": dict(normalized_reasons.most_common()),
        "attempts_by_ticker": dict(by_ticker.most_common()),
    }


def summarize_scan_cycles(scan_cycles: list[dict[str, Any]]) -> dict[str, Any]:
    if not scan_cycles:
        return {
            "cycles": 0,
            "latest_trade_mode": None,
            "latest_priced_count": 0,
            "latest_ai_approved_count": 0,
            "latest_trades_executed_count": 0,
        }

    latest = scan_cycles[0]
    return {
        "cycles": len(scan_cycles),
        "latest_trade_mode": latest.get("trade_mode"),
        "latest_priced_count": int(latest.get("priced_count") or 0),
        "latest_ai_approved_count": int(latest.get("ai_approved_count") or 0),
        "latest_trades_executed_count": int(latest.get("trades_executed_count") or 0),
    }


def build_feedback_snapshot(
    *,
    trades: list[dict[str, Any]],
    order_attempts: list[dict[str, Any]],
    scan_cycles: list[dict[str, Any]],
    daily_state: dict[str, Any],
    service_errors: list[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    closed_option_trades: list[dict[str, Any]] | None = None,
    option_exit_attempts: list[dict[str, Any]] | None = None,
    rejected_candidate_learning: dict[str, Any] | None = None,
    near_miss_learning: dict[str, Any] | None = None,
) -> dict[str, Any]:
    closed_option_trades = closed_option_trades or []
    option_exit_attempts = option_exit_attempts or []
    return {
        "trade_summary": summarize_trades(trades, daily_state),
        "order_summary": summarize_order_attempts(order_attempts),
        "scan_summary": summarize_scan_cycles(scan_cycles),
        "option_profitability": summarize_option_profitability(closed_option_trades),
        "freshness_path_performance": summarize_freshness_path_performance(closed_option_trades),
        "trade_funnel": summarize_trade_funnel(scan_cycles),
        "exit_quality": summarize_option_exit_quality(option_exit_attempts),
        "hard_block_audit": summarize_hard_block_audit(scan_cycles),
        "rejected_candidate_learning": rejected_candidate_learning or {},
        "near_miss_learning": near_miss_learning or {},
        "service_error_count": len(service_errors),
        "open_positions": open_positions,
        "raw_counts": {
            "trades": len(trades),
            "order_attempts": len(order_attempts),
            "scan_cycles": len(scan_cycles),
            "service_errors": len(service_errors),
            "closed_option_trades": len(closed_option_trades),
            "option_exit_attempts": len(option_exit_attempts),
        },
    }
