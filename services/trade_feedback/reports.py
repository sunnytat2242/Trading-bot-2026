from __future__ import annotations

from typing import Any


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def _top_items(items: dict[str, Any], *, limit: int = 3) -> list[tuple[str, Any]]:
    return list(items.items())[:limit] if items else []


def format_feedback_report(snapshot: dict[str, Any], anomalies: list[str]) -> str:
    trade = snapshot["trade_summary"]
    order = snapshot["order_summary"]
    scan = snapshot["scan_summary"]
    option_profitability = snapshot.get("option_profitability", {})
    freshness_path_performance = snapshot.get("freshness_path_performance", {})
    trade_funnel = snapshot.get("trade_funnel", {})
    exit_quality = snapshot.get("exit_quality", {})
    hard_block_audit = snapshot.get("hard_block_audit", {})
    rejected_candidate_learning = snapshot.get("rejected_candidate_learning", {})
    near_miss_learning = snapshot.get("near_miss_learning", {})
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

    if option_profitability.get("trade_count"):
        lines.extend(["", "Option Attribution:"])
        for bucket, stats in _top_items(option_profitability.get("by_setup_type", {})):
            lines.append(
                f"- Setup {bucket}: {stats['trade_count']} trades, "
                f"win {_pct(stats['win_rate'])}, avg P&L ${stats['average_pnl']:,.2f}"
            )
        for bucket, stats in _top_items(option_profitability.get("by_dte_bucket", {})):
            lines.append(
                f"- DTE {bucket}: {stats['trade_count']} trades, "
                f"expectancy ${stats['expectancy']:,.2f}"
            )

    if freshness_path_performance.get("trade_count"):
        lines.extend(["", "Freshness Path Performance:"])
        for bucket, stats in _top_items(freshness_path_performance.get("by_freshness_path", {})):
            lines.append(
                f"- Path {bucket}: {stats['trade_count']} trades, "
                f"win {_pct(stats['win_rate'])}, avg P&L ${stats['average_pnl']:,.2f}"
            )
        ordinary = freshness_path_performance.get("override_vs_ordinary", {}).get(
            "ordinary_freshness_pass"
        )
        override = freshness_path_performance.get("override_vs_ordinary", {}).get("override_path")
        if ordinary or override:
            lines.append("- Override vs ordinary:")
            if override:
                lines.append(
                    f"  override {override['trade_count']} trades, "
                    f"expectancy ${override['expectancy']:,.2f}, "
                    f"win {_pct(override['win_rate'])}"
                )
            if ordinary:
                lines.append(
                    f"  ordinary {ordinary['trade_count']} trades, "
                    f"expectancy ${ordinary['expectancy']:,.2f}, "
                    f"win {_pct(ordinary['win_rate'])}"
                )

    if trade_funnel.get("counts"):
        lines.extend(["", "Trade Funnel:"])
        counts = trade_funnel["counts"]
        lines.append(f"- Candidates: {counts.get('candidates_found', 0)}")
        lines.append(f"- Passed signal gate: {counts.get('passed_signal_gate', 0)}")
        lines.append(f"- Passed macro: {counts.get('passed_macro_filter', 0)}")
        lines.append(f"- Passed contract filter: {counts.get('passed_contract_filter', 0)}")
        lines.append(f"- Passed EV veto: {counts.get('passed_ev_veto', 0)}")
        lines.append(f"- Passed portfolio risk: {counts.get('passed_portfolio_risk', 0)}")
        lines.append(f"- Executed: {counts.get('executed', 0)}")

    if exit_quality.get("by_exit_mode"):
        lines.extend(["", "Exit Quality:"])
        for mode, stats in _top_items(exit_quality["by_exit_mode"]):
            lines.append(
                f"- {mode}: {stats['attempt_count']} attempts, "
                f"retry {_pct(stats['retry_rate'])}, "
                f"escalated {_pct(stats['escalated_pct'])}, "
                f"avg slip {stats['average_slippage']:.4f}"
            )

    if hard_block_audit.get("by_category"):
        lines.extend(["", "Hard Blocks:"])
        for category, count in _top_items(hard_block_audit["by_category"]):
            lines.append(f"- {category}: {count}")
        for reason_code, count in _top_items(hard_block_audit.get("top_reason_codes", {})):
            lines.append(f"- code {reason_code}: {count}")
        for reason, count in _top_items(hard_block_audit.get("top_reasons", {})):
            lines.append(f"- reason {reason}: {count}")

    if rejected_candidate_learning.get("total_rows"):
        lines.extend(["", "Rejected Candidate Learning:"])
        lines.append(f"- Rows: {rejected_candidate_learning['total_rows']}")
        lines.append(
            f"- Avg fwd 15m / 30m: "
            f"{_fmt_pct(rejected_candidate_learning.get('avg_fwd_15m_return'))} / "
            f"{_fmt_pct(rejected_candidate_learning.get('avg_fwd_30m_return'))}"
        )
        for reason_code, count in _top_items(
            rejected_candidate_learning.get("top_reason_codes", {})
        ):
            lines.append(f"- code {reason_code}: {count}")

    if near_miss_learning.get("total_rows"):
        lines.extend(["", "Near Miss Learning:"])
        lines.append(f"- Rows: {near_miss_learning['total_rows']}")
        lines.append(f"- Avg score: {_fmt_pct(near_miss_learning.get('avg_near_miss_score'))}")
        lines.append(
            f"- Avg fwd 15m / 30m: "
            f"{_fmt_pct(near_miss_learning.get('avg_fwd_15m_return'))} / "
            f"{_fmt_pct(near_miss_learning.get('avg_fwd_30m_return'))}"
        )
        for reason, count in _top_items(near_miss_learning.get("top_reasons", {})):
            lines.append(f"- reason {reason}: {count}")
        uw_review = near_miss_learning.get("uw_bullish_late_after_breakout_review", {})
        if uw_review.get("total_rows"):
            lines.extend(["", "UW Freshness Review:"])
            lines.append(
                "- Liquid bullish UW primary blocked as late_after_breakout: "
                f"{uw_review['total_rows']}"
            )
            lines.append(
                f"- Avg fwd 15m / 30m: "
                f"{_fmt_pct(uw_review.get('avg_fwd_15m_return'))} / "
                f"{_fmt_pct(uw_review.get('avg_fwd_30m_return'))}"
            )
            lines.append(f"- Avg score: {_fmt_pct(uw_review.get('avg_near_miss_score'))}")
            for symbol, count in _top_items(uw_review.get("top_symbols", {})):
                lines.append(f"- symbol {symbol}: {count}")

    if anomalies:
        lines.extend(["", "Anomalies:"])
        for item in anomalies:
            lines.append(f"- {item}")

    if recommendations:
        lines.extend(["", "Recommendations:"])
        for item in recommendations:
            lines.append(f"- {item}")

    return "\n".join(lines)
