from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any


def _as_float(value: Any) -> float:
    if value is None:
        return 0.0
    return float(value)


def _status_text(row: dict[str, Any]) -> str:
    return str(row.get("status") or "").lower()


def _expectancy(rows: list[dict[str, Any]]) -> float:
    closed = [row for row in rows if _status_text(row) == "closed"]
    if not closed:
        return 0.0
    winners = [
        _as_float(row.get("actual_pnl")) for row in closed if _as_float(row.get("actual_pnl")) > 0
    ]
    losers = [
        abs(_as_float(row.get("actual_pnl")))
        for row in closed
        if _as_float(row.get("actual_pnl")) < 0
    ]
    win_rate = (len(winners) / len(closed)) if closed else 0.0
    avg_win = (sum(winners) / len(winners)) if winners else 0.0
    avg_loss = (sum(losers) / len(losers)) if losers else 0.0
    return (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss)


def _summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [row for row in rows if _status_text(row) == "closed"]
    winners = [row for row in closed if _as_float(row.get("actual_pnl")) > 0]
    losers = [row for row in closed if _as_float(row.get("actual_pnl")) < 0]
    confirmed = [row for row in rows if row.get("thesis_confirmed_3bars") is not None]
    clean_execution = [row for row in rows if (row.get("execution_quality") or "") == "clean"]
    total_attempts = sum(int(row.get("attempt_count") or 0) for row in rows)
    total_cancelled = sum(int(row.get("cancelled_attempt_count") or 0) for row in rows)
    total_slippage_samples = sum(int(row.get("slippage_samples") or 0) for row in rows)

    return {
        "total_trades": len(rows),
        "closed_trades": len(closed),
        "open_trades": len(rows) - len(closed),
        "winners": len(winners),
        "losers": len(losers),
        "win_rate": (len(winners) / len(closed)) if closed else 0.0,
        "net_pnl": sum(_as_float(row.get("actual_pnl")) for row in closed),
        "avg_pnl": (sum(_as_float(row.get("actual_pnl")) for row in closed) / len(closed))
        if closed
        else 0.0,
        "expectancy": _expectancy(rows),
        "thesis_confirm_rate": (
            sum(1 for row in confirmed if row.get("thesis_confirmed_3bars")) / len(confirmed)
        )
        if confirmed
        else 0.0,
        "clean_execution_rate": (len(clean_execution) / len(rows)) if rows else 0.0,
        "cancel_rate": (total_cancelled / total_attempts) if total_attempts else 0.0,
        "avg_attempts": (total_attempts / len(rows)) if rows else 0.0,
        "avg_slippage_bps": (
            sum(
                _as_float(row.get("avg_slippage_bps")) * int(row.get("slippage_samples") or 0)
                for row in rows
            )
            / total_slippage_samples
        )
        if total_slippage_samples
        else 0.0,
    }


def _bucket_rows(
    rows: list[dict[str, Any]],
    *,
    key_fn: Callable[[dict[str, Any]], str],
) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[key_fn(row)].append(row)

    summarized = []
    for label, bucket in buckets.items():
        summary = _summarize_rows(bucket)
        summary["label"] = label
        summarized.append(summary)

    return sorted(
        summarized,
        key=lambda item: (-int(item["total_trades"]), -float(item["net_pnl"]), str(item["label"])),
    )


def build_trade_review_scorecard(
    rows: list[dict[str, Any]],
    *,
    days: int,
    unreviewed_count: int = 0,
) -> dict[str, Any]:
    overview = _summarize_rows(rows)
    overview["reviewed_trades"] = overview["total_trades"]
    overview["unreviewed_trades"] = int(unreviewed_count)
    overview["review_coverage"] = (
        (overview["reviewed_trades"] / (overview["reviewed_trades"] + int(unreviewed_count)))
        if (overview["reviewed_trades"] + int(unreviewed_count))
        else 0.0
    )

    return {
        "days": days,
        "overview": overview,
        "by_setup_family": _bucket_rows(
            rows, key_fn=lambda row: str(row.get("setup_family") or "unknown")
        ),
        "by_entry_confirmation": _bucket_rows(
            rows, key_fn=lambda row: str(row.get("entry_confirmation") or "unknown")
        ),
        "by_direction_alignment": _bucket_rows(
            rows, key_fn=lambda row: str(row.get("direction_alignment") or "unknown")
        ),
        "by_ticker": _bucket_rows(rows, key_fn=lambda row: str(row.get("ticker") or "unknown")),
        "by_regime": _bucket_rows(rows, key_fn=lambda row: str(row.get("regime") or "unknown")),
        "by_reversal": _bucket_rows(
            rows,
            key_fn=lambda row: "reversal" if row.get("is_reversal_trade") else "normal",
        ),
        "by_dominant_failure": _bucket_rows(
            rows, key_fn=lambda row: str(row.get("dominant_failure") or "unknown")
        ),
        "by_exit_quality": _bucket_rows(
            rows, key_fn=lambda row: str(row.get("exit_quality") or "unknown")
        ),
        "reviewed_trades": rows,
    }
