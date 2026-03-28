from __future__ import annotations

from typing import Any


def _confidence_level(*, trade_count: int) -> str:
    if trade_count >= 30:
        return "high"
    if trade_count >= 10:
        return "medium"
    return "low"


def _format_top_symbols(row: dict[str, Any]) -> str:
    symbols = row.get("top_symbols") or []
    if not symbols:
        return "the current names clustered under this rule"

    labels: list[str] = []
    for item in symbols[:3]:
        symbol = str(item.get("symbol") or "").strip()
        count = int(item.get("count") or 0)
        if symbol:
            labels.append(f"{symbol} ({count})")
    return ", ".join(labels) if labels else "the current names clustered under this rule"


def build_recommendations(analysis: dict[str, Any], *, limit: int = 3) -> list[dict[str, Any]]:
    recommendations: list[dict[str, Any]] = []
    for row in analysis.get("by_rejection_reason", []):
        win_rate = float(row.get("win_rate") or 0.0)
        trade_count = int(row.get("trade_count") or 0)
        avg_forward_return = float(row.get("avg_forward_return") or 0.0)
        reason = str(row.get("rejection_reason") or "unknown")
        top_symbols = row.get("top_symbols") or []

        if win_rate > 0.55 and trade_count > 20 and avg_forward_return > 0:
            action_type = "TEST"
        elif (win_rate > 0.55 or avg_forward_return > 0) and trade_count >= 5:
            action_type = "INVESTIGATE"
        else:
            action_type = "KEEP"

        if action_type == "TEST":
            exact_condition = (
                "Paper-only shadow test for this exact reject reason, limited to "
                f"{_format_top_symbols(row)}; keep all other reject reasons unchanged."
            )
        elif action_type == "INVESTIGATE":
            exact_condition = (
                "Do not change live behavior. Review only this reject reason in the "
                "current clustered names before proposing any paper-only test."
            )
        else:
            exact_condition = (
                "Keep this rule unchanged unless the same reject reason builds a larger, "
                "repeatable sample with profitable post-rejection follow-through."
            )

        why = (
            f"Observed win rate {win_rate:.2f}, average forward return {avg_forward_return:.2%}, "
            f"sample size {trade_count}. "
            + (
                f"Most affected names: {_format_top_symbols(row)}."
                if top_symbols
                else "No stable symbol concentration was available."
            )
        )

        recommendations.append(
            {
                "rule_being_tested": reason,
                "exact_condition": exact_condition,
                "why": why,
                "sample_size": trade_count,
                "confidence_level": _confidence_level(trade_count=trade_count),
                "action_type": action_type,
                "observed_win_rate": win_rate,
                "observed_avg_forward_return": avg_forward_return,
                "observed_top_symbols": top_symbols,
            }
        )

    recommendations.sort(
        key=lambda item: (
            {"TEST": 0, "INVESTIGATE": 1, "KEEP": 2}.get(str(item["action_type"]), 3),
            -int(item["sample_size"]),
            -float(item["observed_win_rate"]),
            str(item["rule_being_tested"]),
        )
    )
    return recommendations[:limit]
