from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from monitoring.service_health import OperatorSnapshot


@dataclass(frozen=True)
class ScanSummaryView:
    scanner_count: int
    merged_count: int
    minervini_passed: int
    gate_passed: list[dict[str, Any]]
    gate_blocked: list[dict[str, Any]]
    ai_approved: list[dict[str, Any]]
    ai_rejected: list[dict[str, Any]]
    macro_blocked: list[dict[str, Any]]
    trades_allocated: int
    approval_mode: str = "ai"
    freshness_enabled: bool = False
    minervini_ambiguous_count: int = 0
    freshness_passed_count: int = 0
    freshness_blocked_count: int = 0
    freshness_block_reasons: dict[str, int] | None = None
    source_bucket_counts: dict[str, int] | None = None
    db_backed_count: int = 0
    priced_count: int = 0
    ready_count: int = 0
    warming_count: int = 0
    unavailable_count: int = 0
    ai_queue_count: int = 0
    ai_queue_cap: int = 0
    ai_deferred_count: int = 0
    top_candidates_count: int = 0
    enriched_count: int = 0
    signals_built_count: int = 0
    ai_evaluated: int = 0
    ai_timeouts: int = 0
    scan_duration_ms: int = 0
    skipped_reason: str | None = None
    last_ai_approval_at: datetime | None = None
    ai_cycle_history: tuple[dict[str, int], ...] = ()
    positions_summary: str = ""


def render_startup_message(snapshot: OperatorSnapshot, now_et: datetime) -> str:
    msg = (
        f"<b>Trading Bot Started</b>\n"
        f"\n"
        f"Mode: {snapshot.mode}\n"
        f"Workflow: {snapshot.broker}/{snapshot.trade_mode}\n"
        f"Time: {now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
        f"Market: {snapshot.market_label}\n"
    )
    if snapshot.next_open_label:
        msg += f"Next open: {snapshot.next_open_label}\n"
    msg += f"Service: {snapshot.service_status}" + (
        f" (pid {snapshot.service_pid})\n" if snapshot.service_pid else "\n"
    )
    msg += "\nAll systems initialized."
    return msg


def render_shutdown_message(snapshot: OperatorSnapshot, now_et: datetime) -> str:
    return (
        f"<b>Trading Bot Shutting Down</b>\n"
        f"\n"
        f"Time: {now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
        f"Workflow: {snapshot.broker}/{snapshot.trade_mode}\n"
        f"\n"
        f"<b>Action needed:</b> Restart the bot before next market open."
    )


def render_scan_summary(summary: ScanSummaryView, now_et: datetime) -> str:
    approval_label = (
        "Mechanical Preflight" if summary.approval_mode == "mechanical_options" else "AI"
    )
    ai_health = _ai_health_label(summary.ai_evaluated, summary.ai_timeouts)
    total_eval = sum(item["evaluated"] for item in summary.ai_cycle_history)
    total_timeouts = sum(item["timeouts"] for item in summary.ai_cycle_history)
    completed_eval = max(0, total_eval - total_timeouts)

    if summary.last_ai_approval_at is None:
        last_ai_approval = "none this session"
    else:
        last_ai_approval = summary.last_ai_approval_at.strftime("%Y-%m-%d %H:%M ET")

    source_counts = summary.source_bucket_counts or {}
    source_parts = [f"{label}={count}" for label, count in source_counts.items()]
    source_line = ", ".join(source_parts) if source_parts else "n/a"
    freshness_reason_counts = summary.freshness_block_reasons or {}
    freshness_reason_line = ", ".join(
        f"{reason}={count}"
        for reason, count in sorted(
            (
                (label, int(value or 0))
                for label, value in freshness_reason_counts.items()
                if int(value or 0) > 0
            ),
            key=lambda item: (-item[1], item[0]),
        )[:3]
    )

    msg = (
        f"<b>Scan Update</b>\n"
        f"{now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
        f"\n"
        f"Approval Mode: {approval_label}"
    )
    if summary.approval_mode == "ai":
        msg += f"\nAI Health: {ai_health}"
        if summary.ai_evaluated > 0:
            msg += f" ({summary.ai_timeouts}/{summary.ai_evaluated} timeouts this cycle)"
    msg += (
        f"\n"
        f"Candidates: {summary.scanner_count} from scanner, "
        f"{summary.merged_count} after universe merge\n"
        f"Sources: {source_line}\n"
        f"Funnel: {summary.db_backed_count} known instruments, {summary.priced_count} priced, "
        f"{summary.ready_count} ready, {summary.warming_count} warming, "
        f"{summary.unavailable_count} unavailable\n"
    )
    msg += f"Post-template: {summary.minervini_passed} Minervini-clear"
    if summary.minervini_ambiguous_count > 0:
        msg += f", {summary.minervini_ambiguous_count} ambiguous"
    if summary.freshness_enabled:
        msg += (
            f", {summary.freshness_passed_count} passed freshness, "
            f"{summary.freshness_blocked_count} blocked freshness"
        )
    msg += (
        ", "
        f"{summary.ai_queue_count}/{summary.ai_queue_cap} queued for "
        f"{'AI' if summary.approval_mode == 'ai' else 'mechanical preflight'}"
        + (f", {summary.ai_deferred_count} deferred" if summary.ai_deferred_count > 0 else "")
        + ", "
        f"{summary.enriched_count} enriched, "
        f"{summary.signals_built_count} signals built\n"
    )
    if summary.freshness_enabled and freshness_reason_line:
        msg += f"Freshness blockers: {freshness_reason_line}\n"
    msg += (
        f"Rules Check: {len(summary.gate_passed)} passed gate / "
        f"{len(summary.gate_blocked)} blocked\n"
        f"Selection: {len(summary.ai_approved)} approved / {len(summary.ai_rejected)} rejected\n"
        f"Trades allocated: {summary.trades_allocated}\n"
        f"Timing: {summary.scan_duration_ms} ms\n"
    )
    if summary.approval_mode == "ai" and total_eval > 0:
        msg += (
            f"AI trend: {completed_eval}/{total_eval} completed, "
            f"{total_timeouts} timed out (last 20 cycles)\n"
        )
    if summary.approval_mode == "ai":
        msg += f"Last successful AI approval: {last_ai_approval}\n"

    awaiting_review = _awaiting_ai_review(summary)
    if summary.approval_mode == "ai" and awaiting_review:
        msg += "\n<b>Awaiting AI Review:</b>\n"
        for item in awaiting_review[:4]:
            msg += f"  - {_format_candidate_line(item)}\n"

    if summary.ai_approved:
        section_label = "Trade Ideas" if summary.approval_mode != "ai" else "AI Trade Ideas"
        msg += f"\n<b>{section_label}:</b>\n"
        for item in summary.ai_approved[:4]:
            msg += f"  - {_format_ai_decision_line(item, include_reason=False)}\n"

    if summary.ai_rejected:
        section_label = "Rejected in Preflight" if summary.approval_mode != "ai" else "AI Passed On"
        msg += f"\n<b>{section_label}:</b>\n"
        for item in summary.ai_rejected[:3]:
            msg += f"  - {_format_ai_decision_line(item, include_reason=True)}\n"

    if summary.macro_blocked:
        msg += "\n<b>Why Not Trading:</b>\n"
        for item in summary.macro_blocked[:4]:
            msg += f"  - {item['ticker']}: {item['reason']}\n"
    elif summary.skipped_reason:
        msg += f"\n<b>Why Not Trading:</b>\n  - {summary.skipped_reason}\n"

    if summary.positions_summary:
        msg += f"\n{summary.positions_summary}"

    return msg


def format_operator_snapshot(snapshot: OperatorSnapshot) -> str:
    if snapshot.account is None:
        return ""

    lines = [
        "<b>Account:</b>",
        f"  Equity: ${snapshot.account.equity:,.2f}",
        f"  Buying power: ${snapshot.account.buying_power:,.2f}",
        (
            f"  Day P&amp;L: ${snapshot.account.total_day_pnl:,.2f} "
            f"(realized ${snapshot.account.realized_pnl:,.2f}, "
            f"unrealized ${snapshot.account.unrealized_pnl:,.2f})"
        ),
    ]

    reconciliation = snapshot.details.get("startup_reconciliation", {})
    if reconciliation:
        lines.append(
            "<b>Startup Reconciliation:</b>\n"
            f"  matched={reconciliation.get('matched_count', 0)} "
            f"broker_only={reconciliation.get('broker_only_count', 0)} "
            f"db_only={reconciliation.get('db_only_count', 0)} "
            f"qty_mismatch={reconciliation.get('qty_mismatch_count', 0)} "
            f"repaired={reconciliation.get('repair_actions_count', 0)}"
        )

    if snapshot.positions:
        lines.append(f"<b>Open Positions ({len(snapshot.positions)}):</b>")
        for pos in snapshot.positions[:5]:
            lines.append(
                f"  - {pos.symbol}: {pos.qty} @ ${pos.avg_entry_price:.2f} -> ${pos.current_price:.2f} | "
                f"P&amp;L ${pos.unrealized_pl:,.2f} ({pos.unrealized_plpc * 100:.2f}%)"
            )
    else:
        lines.append("<b>Open Positions:</b>\n  - none")

    return "\n".join(lines)


def render_open_positions_block(positions: list[dict[str, Any]]) -> str:
    if not positions:
        return "<b>Open Positions:</b>\n  - none"

    lines = [f"<b>Open Positions ({len(positions)}):</b>"]
    for position in positions:
        lines.append(f"  - {_format_open_position_line(position)}")
    return "\n".join(lines)


def render_position_heartbeat(snapshot: OperatorSnapshot, now_et: datetime) -> str:
    summary = format_operator_snapshot(snapshot)
    return f"<b>Position Heartbeat</b>\n" f"{now_et.strftime('%Y-%m-%d %H:%M ET')}\n\n" f"{summary}"


def _ai_health_label(ai_evaluated: int, ai_timeouts: int) -> str:
    if ai_evaluated <= 0:
        return "N/A"
    if ai_timeouts == 0:
        return "HEALTHY"
    if ai_timeouts >= ai_evaluated:
        return "DOWN"
    return "DEGRADED"


def _awaiting_ai_review(summary: ScanSummaryView) -> list[dict[str, Any]]:
    reviewed = {
        str(item.get("ticker", "")) for item in (*summary.ai_approved, *summary.ai_rejected)
    }
    return [item for item in summary.gate_passed if str(item.get("ticker", "")) not in reviewed]


def _format_candidate_line(item: dict[str, Any]) -> str:
    parts = [str(item.get("ticker", ""))]

    direction = str(item.get("direction", "")).strip()
    if direction:
        parts.append(direction)

    setup = str(item.get("setup", "")).strip()
    if setup:
        parts.append(setup)

    rr_ratio = str(item.get("rr_ratio", "")).strip()
    if rr_ratio:
        parts.append(f"R/R {rr_ratio.strip('()')}")

    return " | ".join(parts)


def _format_ai_decision_line(item: dict[str, Any], *, include_reason: bool) -> str:
    parts = [str(item.get("ticker", ""))]

    direction = str(item.get("direction", "")).strip()
    if direction:
        parts.append(direction)

    conviction = item.get("conviction")
    if conviction not in (None, ""):
        recommendation = _humanize_recommendation(str(item.get("recommendation", "")))
        conviction_text = f"{conviction}%"
        if recommendation:
            conviction_text += f" {recommendation}"
        parts.append(conviction_text)

    if include_reason:
        reason = str(item.get("reason", "")).strip()
        if reason:
            parts.append(reason)
    else:
        key_risk = _humanize_risk(str(item.get("key_risk", "")))
        if key_risk:
            parts.append(f"watch: {key_risk}")

    return " | ".join(parts)


def _humanize_recommendation(value: str) -> str:
    if not value:
        return ""
    return value.replace("_", " ")


def _humanize_risk(value: str) -> str:
    if not value:
        return ""
    return value.replace("_", " ")


def _format_open_position_line(position: dict[str, Any]) -> str:
    opt = f" {position['option_type'].upper()[:1]}" if position.get("option_type") else ""
    strike_value = position.get("strike")
    strike = f"${strike_value:.0f}" if strike_value else ""
    direction = str(position.get("direction", "")).upper()[:1]
    contracts = position.get("contracts", "?")
    entry_price = float(position.get("entry_price") or 0)
    line = (
        f"{position.get('ticker', '')}{opt} {strike} "
        f"{direction} {contracts}x @ ${entry_price:.2f}"
    ).strip()

    status = str(position.get("resolution_status", "")).strip()
    if status:
        line += f" [{status}]"

    broker_qty = position.get("broker_qty")
    db_qty = position.get("db_qty")
    if status == "quantity_mismatch" and broker_qty is not None and db_qty is not None:
        line += f" broker={abs(int(broker_qty))} db={abs(int(db_qty))}"

    return line
