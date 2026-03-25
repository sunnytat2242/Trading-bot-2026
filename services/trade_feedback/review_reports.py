from __future__ import annotations

from typing import Any


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _append_bucket_section(
    lines: list[str],
    title: str,
    rows: list[dict[str, Any]],
    *,
    limit: int = 6,
) -> None:
    if not rows:
        return

    lines.extend(["", f"{title}:"])
    for row in rows[:limit]:
        lines.append(
            "- "
            f"{row['label']}: trades={row['total_trades']} "
            f"closed={row['closed_trades']} "
            f"win={_pct(row['win_rate'])} "
            f"net={_money(row['net_pnl'])} "
            f"exp={_money(row['expectancy'])}"
        )


def format_trade_review_scorecard(scorecard: dict[str, Any]) -> str:
    overview = scorecard["overview"]
    lines = [
        f"Trade Review Scorecard ({scorecard['days']} days)",
        "",
        "Coverage:",
        f"- Reviewed trades: {overview['reviewed_trades']}",
        f"- Unreviewed trades: {overview['unreviewed_trades']}",
        f"- Review coverage: {_pct(overview['review_coverage'])}",
        "",
        "Overview:",
        f"- Closed trades: {overview['closed_trades']}",
        f"- Winners / Losers: {overview['winners']} / {overview['losers']}",
        f"- Win rate: {_pct(overview['win_rate'])}",
        f"- Net P&L: {_money(overview['net_pnl'])}",
        f"- Avg P&L: {_money(overview['avg_pnl'])}",
        f"- Expectancy: {_money(overview['expectancy'])}",
        f"- Thesis confirmed within 3 bars: {_pct(overview['thesis_confirm_rate'])}",
        f"- Clean execution rate: {_pct(overview['clean_execution_rate'])}",
        f"- Cancel rate: {_pct(overview['cancel_rate'])}",
        f"- Avg attempts per trade: {overview['avg_attempts']:.2f}",
        f"- Avg slippage: {overview['avg_slippage_bps']:.1f}bps",
    ]

    _append_bucket_section(lines, "Setup Families", scorecard.get("by_setup_family", []))
    _append_bucket_section(lines, "Entry Confirmation", scorecard.get("by_entry_confirmation", []))
    _append_bucket_section(
        lines, "Direction Alignment", scorecard.get("by_direction_alignment", [])
    )
    _append_bucket_section(lines, "Regimes", scorecard.get("by_regime", []))
    _append_bucket_section(lines, "Reversal Split", scorecard.get("by_reversal", []), limit=4)
    _append_bucket_section(lines, "Dominant Failures", scorecard.get("by_dominant_failure", []))
    _append_bucket_section(lines, "Tickers", scorecard.get("by_ticker", []), limit=8)

    return "\n".join(lines)
