from __future__ import annotations

from typing import Any


def detect_anomalies(snapshot: dict[str, Any]) -> list[str]:
    order_summary = snapshot.get("order_summary", {})
    trade_summary = snapshot.get("trade_summary", {})
    scan_summary = snapshot.get("scan_summary", {})
    anomalies: list[str] = []

    if (order_summary.get("cancel_rate") or 0.0) >= 0.40:
        anomalies.append("High order cancellation rate")
    if int(snapshot.get("service_error_count") or 0) > 0:
        anomalies.append("Recent service errors detected")
    if (trade_summary.get("net_realized_pnl") or 0.0) < 0:
        anomalies.append("Negative realized P&L in current window")
    if int(scan_summary.get("latest_ai_approved_count") or 0) > 0 and int(scan_summary.get("latest_trades_executed_count") or 0) == 0:
        anomalies.append("AI approved trades but none executed in latest cycle")

    return anomalies

