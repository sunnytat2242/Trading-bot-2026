from __future__ import annotations

from typing import Any


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def format_feedback_report(snapshot: dict[str, Any], anomalies: list[str]) -> str:
    trade = snapshot["trade_summary"]
    order = snapshot["order_summary"]
    scan = snapshot["scan_summary"]
    open_positions = snapshot.get("open_positions", [])
    recommendations = snapshot.get("recommendations", [])

    lines = [
        "Trade Feedback Summary",
        "",
        "Trades:",
        f"- Total: {trade['total_trades']}",
        f"- Open: {trade['open_trades']}",
        f"- Closed: {trade['closed_trades']}",
        f"- Winners / Losers: {trade['winners']} / {trade['losers']}",
        f"- Win rate: {_pct(trade['win_rate'])}",
        f"- Realized P&L: ${trade['net_realized_pnl']:,.2f}",
        f"- Unrealized P&L: ${trade['net_unrealized_pnl']:,.2f}",
        f"- Expectancy: ${trade['expectancy']:,.2f}",
        "",
        "Orders:",
        f"- Attempts: {order['total_attempts']}",
        f"- Fill rate: {_pct(order['fill_rate'])}",
        f"- Cancel rate: {_pct(order['cancel_rate'])}",
        f"- Reject rate: {_pct(order['reject_rate'])}",
    ]

    if order["failure_reasons"]:
        lines.append("- Failure reasons:")
        for reason, count in order["failure_reasons"].items():
            lines.append(f"  {count}x {reason}")
    if order.get("normalized_reasons"):
        lines.append("- Normalized reasons:")
        for reason, count in order["normalized_reasons"].items():
            lines.append(f"  {count}x {reason}")

    lines.extend(
        [
            "",
            "Latest Scan:",
            f"- Trade mode: {scan['latest_trade_mode'] or 'n/a'}",
            f"- Priced: {scan['latest_priced_count']}",
            f"- AI approved: {scan['latest_ai_approved_count']}",
            f"- Executed: {scan['latest_trades_executed_count']}",
            "",
            f"Open positions tracked: {len(open_positions)}",
        ]
    )

    if trade.get("by_ticker"):
        lines.extend(["", "Trade Breakdown By Ticker:"])
        for ticker, count in list(trade["by_ticker"].items())[:5]:
            lines.append(f"- {ticker}: {count}")

    if trade.get("by_regime"):
        lines.extend(["", "Trade Breakdown By Regime:"])
        for regime, count in trade["by_regime"].items():
            lines.append(f"- {regime}: {count}")

    if anomalies:
        lines.extend(["", "Anomalies:"])
        for item in anomalies:
            lines.append(f"- {item}")

    if recommendations:
        lines.extend(["", "Recommendations:"])
        for item in recommendations:
            lines.append(f"- {item}")

    return "\n".join(lines)
