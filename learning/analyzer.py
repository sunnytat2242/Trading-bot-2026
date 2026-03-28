from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REASON_COLUMNS = ("reason", "reject_reason")
FORWARD_RETURN_COLUMNS = ("fwd_15m_return", "fwd_30m_return", "fwd_5m_return")
TICKER_COLUMNS = ("ticker", "symbol")


def load_rejected_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def detect_reason_column(rows: list[dict[str, str]]) -> str | None:
    if not rows:
        return None
    columns = set(rows[0].keys())
    for column in REASON_COLUMNS:
        if column in columns:
            return column
    return None


def detect_forward_return_column(rows: list[dict[str, str]]) -> str | None:
    if not rows:
        return None
    columns = set(rows[0].keys())
    for column in FORWARD_RETURN_COLUMNS:
        if column in columns:
            return column
    return None


def detect_ticker_column(rows: list[dict[str, str]]) -> str | None:
    if not rows:
        return None
    columns = set(rows[0].keys())
    for column in TICKER_COLUMNS:
        if column in columns:
            return column
    return None


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def analyze_rejections(rows: list[dict[str, str]]) -> dict[str, Any]:
    reason_column = detect_reason_column(rows)
    forward_return_column = detect_forward_return_column(rows)
    ticker_column = detect_ticker_column(rows)
    if reason_column is None:
        raise ValueError("No rejection reason column found.")
    if forward_return_column is None:
        raise ValueError("No forward return column found.")

    grouped_returns: defaultdict[str, list[float]] = defaultdict(list)
    grouped_tickers: defaultdict[str, Counter[str]] = defaultdict(Counter)
    total_rejected_trades = 0
    for row in rows:
        reason = str(row.get(reason_column) or "").strip()
        forward_return = _safe_float(row.get(forward_return_column))
        if not reason or forward_return is None:
            continue
        grouped_returns[reason].append(forward_return)
        if ticker_column is not None:
            ticker = str(row.get(ticker_column) or "").strip()
            if ticker:
                grouped_tickers[reason][ticker] += 1
        total_rejected_trades += 1

    by_reason: list[dict[str, Any]] = []
    for reason, returns in grouped_returns.items():
        win_count = sum(1 for value in returns if value > 0.0)
        trade_count = len(returns)
        by_reason.append(
            {
                "rejection_reason": reason,
                "win_rate": (win_count / trade_count) if trade_count else 0.0,
                "avg_forward_return": (sum(returns) / trade_count) if trade_count else 0.0,
                "trade_count": trade_count,
                "top_symbols": [
                    {"symbol": ticker, "count": count}
                    for ticker, count in grouped_tickers.get(reason, Counter()).most_common(5)
                ],
            }
        )

    by_reason.sort(
        key=lambda item: (
            -int(item["trade_count"]),
            -float(item["win_rate"]),
            str(item["rejection_reason"]),
        )
    )
    return {
        "reason_column": reason_column,
        "forward_return_column": forward_return_column,
        "ticker_column": ticker_column,
        "total_rejected_trades": total_rejected_trades,
        "by_rejection_reason": by_reason,
    }
