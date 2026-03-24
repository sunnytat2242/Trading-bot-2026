from __future__ import annotations

from typing import Any


def build_recommendations(snapshot: dict[str, Any], anomalies: list[str]) -> list[str]:
    order = snapshot.get("order_summary", {})
    trade = snapshot.get("trade_summary", {})
    recommendations: list[str] = []

    fill_timeout_count = int(order.get("normalized_reasons", {}).get("fill_timeout", 0))
    illiquidity_count = int(order.get("normalized_reasons", {}).get("illiquidity_block", 0))
    execution_error_count = int(order.get("normalized_reasons", {}).get("execution_error", 0))

    if fill_timeout_count >= 3:
        recommendations.append(
            "Review contract selection and entry routing for names with repeated fill timeouts."
        )
    if illiquidity_count >= 1:
        recommendations.append(
            "Tighten spread/liquidity filters or add a ticker denylist for contracts repeatedly blocked as illiquid."
        )
    if execution_error_count >= 1:
        recommendations.append(
            "Audit execution telemetry and lifecycle state handling before changing strategy parameters."
        )
    if (trade.get("net_realized_pnl") or 0.0) < 0:
        recommendations.append(
            "Run a regime and ticker breakdown before changing core signal logic; execution and selection may be the larger issue."
        )
    if "High order cancellation rate" in anomalies and not recommendations:
        recommendations.append(
            "Prioritize cancellation analysis before adding new strategy complexity."
        )

    if not recommendations:
        recommendations.append(
            "No urgent changes flagged; continue collecting data and review expectancy by ticker, regime, and contract bucket."
        )

    return recommendations

