"""
Lightweight read-only monitoring agent for paper trading sessions.

Purpose:
    - Observe the bot without affecting trading logic
    - Summarize why trades were taken, skipped, and exited
    - Surface obvious warnings/errors during the session

Usage:
    python scripts/monitor_agent.py
    python scripts/monitor_agent.py --telegram
    python scripts/monitor_agent.py --once
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import fcntl
import json
import logging
import os
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
LOG_DIR = PROJECT_ROOT / "logs"

from app.runtime_state import read_runtime_state
from config.settings import settings
from core.clock import market_clock
from db.connection import db
from monitoring.db_queries import MonitoringQueries

logger = logging.getLogger("monitor_agent")
LOCK_PATH = LOG_DIR / "monitor_agent.lock"
_LOCK_HANDLE = None


@dataclass
class LogEvent:
    kind: str
    ticker: str = ""
    reason: str = ""
    raw: str = ""


@dataclass
class ServiceHealthSnapshot:
    service_name: str
    label: str
    expected: bool
    status: str = "unknown"
    issue_code: str | None = None
    issue_detail: str = ""
    heartbeat_at: datetime | None = None
    runtime_updated_at: datetime | None = None
    details: dict[str, Any] | None = None

    @property
    def healthy(self) -> bool:
        return self.issue_code is None

    @property
    def summary(self) -> str:
        if self.healthy:
            return self.status
        return f"{self.status} ({self.issue_detail or self.issue_code})"


class LogTail:
    """Track appended lines from a log file using a persistent byte offset."""

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0

    def read_new_lines(self) -> list[str]:
        if not self.path.exists():
            return []

        size = self.path.stat().st_size
        if size < self.offset:
            # Log rotated/truncated.
            self.offset = 0

        with self.path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(self.offset)
            lines = f.readlines()
            self.offset = f.tell()
        return [line.rstrip("\n") for line in lines]


def acquire_instance_lock(path: Path = LOCK_PATH):
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def release_instance_lock(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def parse_log_event(line: str) -> LogEvent | None:
    """Extract simple monitoring events from existing log lines."""
    stripped = line.strip()
    if not stripped:
        return None

    # Structured rejection log from signal_gate.
    if '{"event": "trade_rejected"' in stripped or '"event": "trade_rejected"' in stripped:
        try:
            json_start = stripped.index("{")
            payload = json.loads(stripped[json_start:])
            return LogEvent(
                kind="skipped",
                ticker=str(payload.get("ticker", "")),
                reason=str(payload.get("gate", payload.get("failing_value", ""))),
                raw=stripped,
            )
        except Exception:
            pass

    if "Recorded stock trade:" in stripped or "Recorded trade entry:" in stripped:
        ticker = ""
        parts = stripped.split()
        for idx, part in enumerate(parts):
            if part in {"trade:", "entry:"} and idx + 2 < len(parts):
                ticker = parts[idx + 2]
        if not ticker and parts:
            ticker = parts[-1]
        return LogEvent(kind="traded", ticker=ticker, reason="entry_recorded", raw=stripped)

    if "Signal APPROVED:" in stripped:
        after = stripped.split("Signal APPROVED:", 1)[1].strip()
        ticker = after.split()[0] if after else ""
        return LogEvent(kind="approved", ticker=ticker, reason="signal_approved", raw=stripped)

    if "STOP triggered:" in stripped:
        ticker = ""
        reason = ""
        parts = stripped.split()
        for idx, part in enumerate(parts):
            if "reason=" in part:
                reason = part.split("reason=", 1)[1]
            if part.startswith("trade_id=") and idx + 1 < len(parts):
                ticker = parts[idx + 1]
        return LogEvent(kind="exited", ticker=ticker, reason=reason or "stop", raw=stripped)

    if "EARNINGS PROXIMITY:" in stripped:
        after = stripped.split("EARNINGS PROXIMITY:", 1)[1].strip()
        ticker = after.split()[0] if after else ""
        return LogEvent(kind="exited", ticker=ticker, reason="earnings_proximity", raw=stripped)

    if "MAX HOLD BREACHED:" in stripped:
        after = stripped.split("MAX HOLD BREACHED:", 1)[1].strip()
        ticker = after.split()[0] if after else ""
        return LogEvent(kind="exited", ticker=ticker, reason="max_hold_period", raw=stripped)

    if "Signal BLOCKED:" in stripped:
        after = stripped.split("Signal BLOCKED:", 1)[1].strip()
        ticker = after.split()[0] if after else ""
        return LogEvent(
            kind="blocked_summary", ticker=ticker, reason="signal_blocked", raw=stripped
        )

    if "ERROR" in stripped or "CRITICAL" in stripped:
        return LogEvent(kind="warning", reason="error_or_critical", raw=stripped)

    return None


class MonitorAgent:
    def __init__(self, send_telegram: bool = False):
        self.send_telegram = send_telegram
        self.queries = MonitoringQueries()
        self.log_tails = [
            LogTail(LOG_DIR / "run_paper.log"),
            LogTail(LOG_DIR / "scheduler.log"),
            LogTail(LOG_DIR / "index_reaction.log"),
        ]
        self.traded = Counter()
        self.skipped = Counter()
        self.exited = Counter()
        self.warnings = 0
        self._active_service_alerts: dict[str, str] = {}

    async def _send_message(self, text: str) -> None:
        print(text, flush=True)
        if not self.send_telegram or not settings.telegram.enabled:
            return
        try:
            import telegram

            bot = telegram.Bot(token=settings.telegram.bot_token)
            await bot.send_message(chat_id=settings.telegram.chat_id, text=text)
        except Exception as exc:
            logger.warning("Monitor agent Telegram send failed: %s", exc)

    async def process_new_logs(self) -> None:
        for tail in self.log_tails:
            for line in tail.read_new_lines():
                event = parse_log_event(line)
                if not event:
                    continue
                if event.kind == "traded":
                    self.traded[event.ticker or "UNKNOWN"] += 1
                elif event.kind == "skipped":
                    self.skipped[event.reason or "unknown"] += 1
                elif event.kind == "exited":
                    self.exited[event.reason or "unknown"] += 1
                elif event.kind == "warning":
                    self.warnings += 1

    def _is_pid_running(self, pid: int | None) -> bool:
        if pid is None:
            return False
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False

    def _parse_runtime_timestamp(self, value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed

    def _service_expected(self, service_name: str, now_et: datetime) -> bool:
        if service_name == "index_reaction":
            return (
                settings.index_reaction.enabled
                and settings.index_reaction.runtime_enabled
                and market_clock.is_market_open(now_et)
            )
        return market_clock.is_market_open(now_et)

    def _stale_threshold_sec(self, service_name: str) -> int:
        if service_name == "index_reaction":
            return max(600, int(settings.index_reaction.poll_interval_sec or 120) * 4)
        return max(1800, int(settings.regime.update_interval_min or 30) * 60 * 2)

    async def _collect_service_health(self, service_name: str) -> ServiceHealthSnapshot:
        now_et = market_clock.now_et()
        expected = self._service_expected(service_name, now_et)
        label = "Index reaction" if service_name == "index_reaction" else "Primary bot"
        heartbeat = await self.queries.get_latest_service_heartbeat(service_name)
        runtime_state = read_runtime_state(service_name=service_name) or {}

        status = str(
            (heartbeat["status"] if heartbeat else None) or runtime_state.get("status") or "unknown"
        )
        heartbeat_at = heartbeat["heartbeat_at"] if heartbeat else None
        runtime_updated_at = self._parse_runtime_timestamp(runtime_state.get("updated_at"))
        details = dict(runtime_state)
        if heartbeat and "details" in heartbeat and isinstance(heartbeat["details"], dict):
            details.update(heartbeat["details"])

        issue_code: str | None = None
        issue_detail = ""

        if expected:
            if status in {"failed", "stopping", "stopped"}:
                issue_code = f"status_{status}"
                issue_detail = status
            else:
                threshold_sec = self._stale_threshold_sec(service_name)
                if heartbeat_at is not None:
                    age_sec = max((now_et - heartbeat_at).total_seconds(), 0.0)
                    if age_sec > threshold_sec:
                        issue_code = "heartbeat_stale"
                        issue_detail = f"heartbeat stale {age_sec / 60:.1f}m"
                else:
                    runtime_pid = runtime_state.get("pid")
                    runtime_pid = int(runtime_pid) if str(runtime_pid).isdigit() else None
                    runtime_age_sec = None
                    if runtime_updated_at is not None:
                        runtime_age_sec = max((now_et - runtime_updated_at).total_seconds(), 0.0)
                    if not self._is_pid_running(runtime_pid):
                        issue_code = "process_missing"
                        issue_detail = "process not running"
                    elif runtime_age_sec is None or runtime_age_sec > threshold_sec:
                        issue_code = "runtime_state_stale"
                        issue_detail = "runtime state stale"

            gamma_expired = bool(details.get("gamma_snapshot_expired"))
            if (
                issue_code is None
                and service_name == "index_reaction"
                and gamma_expired
                and not settings.index_reaction.allow_trading_without_gamma
            ):
                issue_code = "gamma_expired"
                issue_detail = "gamma snapshot expired"
            elif issue_code is None and status == "degraded":
                issue_code = "degraded"
                issue_detail = "service degraded"

        return ServiceHealthSnapshot(
            service_name=service_name,
            label=label,
            expected=expected,
            status=status,
            issue_code=issue_code,
            issue_detail=issue_detail,
            heartbeat_at=heartbeat_at,
            runtime_updated_at=runtime_updated_at,
            details=details,
        )

    async def _check_service_health(self) -> None:
        services = ["run_paper"]
        if settings.index_reaction.enabled and settings.index_reaction.runtime_enabled:
            services.append("index_reaction")

        snapshots = [await self._collect_service_health(name) for name in services]
        for snapshot in snapshots:
            previous_issue = self._active_service_alerts.get(snapshot.service_name)
            current_issue = snapshot.issue_code

            if current_issue and current_issue != previous_issue:
                message = (
                    "Engine Health Alert\n"
                    f"Service: {snapshot.label}\n"
                    f"Status: {snapshot.status}\n"
                    f"Issue: {snapshot.issue_detail or current_issue}"
                )
                await self._send_message(message)
                self._active_service_alerts[snapshot.service_name] = current_issue
            elif current_issue is None and previous_issue:
                message = (
                    "Engine Health Recovered\n"
                    f"Service: {snapshot.label}\n"
                    f"Status: {snapshot.status}"
                )
                await self._send_message(message)
                self._active_service_alerts.pop(snapshot.service_name, None)

    async def build_summary(self) -> str:
        daily = await self.queries.get_daily_summary()
        open_position_count = await self.queries.get_open_position_count()
        health = await self.queries.get_system_health("run_paper")
        latest_cycle = await self.queries.get_latest_scan_cycle()
        primary_service = await self._collect_service_health("run_paper")
        index_service = None
        index_summary: dict = {}
        if settings.index_reaction.enabled and settings.index_reaction.runtime_enabled:
            index_service = await self._collect_service_health("index_reaction")
            index_summary = await self.queries.get_index_engine_summary()

        skipped_top = (
            ", ".join(f"{gate}={count}" for gate, count in self.skipped.most_common(3)) or "none"
        )
        traded_top = (
            ", ".join(f"{ticker}={count}" for ticker, count in self.traded.most_common(3)) or "none"
        )
        exited_top = (
            ", ".join(f"{reason}={count}" for reason, count in self.exited.most_common(3)) or "none"
        )

        latest_cycle_summary = "none"
        if latest_cycle:
            latest_cycle_summary = (
                f"scanner={latest_cycle['scanner_count']}, "
                f"gate={latest_cycle['gate_pass_count']}, "
                f"ai={latest_cycle['ai_approved_count']}, "
                f"executed={latest_cycle['trades_executed_count']}"
            )

        lines = [
            "Monitor Summary",
            f"Service: {primary_service.summary}",
            f"Index reaction: {index_service.summary if index_service else 'disabled'}",
            f"Trades today: {daily.get('trade_count', 0)}",
            f"Open positions: {open_position_count}",
            f"Realized PnL: {daily.get('realized_pnl', 0)}",
            f"Top traded: {traded_top}",
            f"Top skipped: {skipped_top}",
            f"Top exits: {exited_top}",
            f"Latest cycle: {latest_cycle_summary}",
            f"Recent warnings/errors: {health.get('recent_errors_1h', 0)} db, {self.warnings} log",
        ]

        if index_summary and "error" not in index_summary:
            closed = index_summary["closed_trades"]
            win_rate = index_summary["win_rate"]
            pnl = index_summary["realized_pnl"]
            open_cnt = index_summary["open_count"]
            cands = index_summary["candidates_built"]
            approved = index_summary["candidates_approved"]
            lines.append(
                f"Index engine: {closed} closed "
                f"({win_rate:.0%} win) PnL=${pnl:+.0f} | "
                f"{open_cnt} open | "
                f"candidates {approved}/{cands} approved"
            )
            if index_summary["open_positions"]:
                for pos in index_summary["open_positions"]:
                    pnl_sign = "+" if pos["current_pnl"] >= 0 else ""
                    lines.append(
                        f"  {pos['symbol']} {pos['strategy']} "
                        f"credit={pos['credit']:.2f} "
                        f"pnl={pnl_sign}{pos['current_pnl']:.0f} "
                        f"put_dist={pos['put_dist']:.1f} call_dist={pos['call_dist']:.1f}"
                    )
            risk_critical = [e for e in index_summary["risk_events"] if e["severity"] == "critical"]
            if risk_critical:
                codes = ", ".join(f"{e['code']}x{e['count']}" for e in risk_critical)
                lines.append(f"  RISK EVENTS: {codes}")

        return "\n".join(lines)

    async def _maybe_emit_summary(
        self,
        now_monotonic: float,
        summary_sec: int,
        *,
        once: bool = False,
    ) -> float:
        """Send summaries during market hours, rescheduling to the next open otherwise."""
        now_et = market_clock.now_et()
        if once or market_clock.is_market_open(now_et):
            summary = await self.build_summary()
            await self._send_message(summary)
            return now_monotonic + summary_sec

        next_open = market_clock.next_market_open(now_et)
        delay_sec = max((next_open - now_et).total_seconds(), 1.0)
        logger.info(
            "Skipping monitor summary outside market hours; next summary window at %s",
            next_open.strftime("%Y-%m-%d %H:%M:%S %Z"),
        )
        return now_monotonic + delay_sec

    async def run(self, poll_sec: int, summary_sec: int, once: bool = False) -> None:
        await db.init()
        try:
            next_summary = asyncio.get_running_loop().time()
            while True:
                await self.process_new_logs()
                await self._check_service_health()

                now = asyncio.get_running_loop().time()
                if now >= next_summary:
                    next_summary = await self._maybe_emit_summary(now, summary_sec, once=once)

                if once:
                    break
                await asyncio.sleep(poll_sec)
        finally:
            await db.close()


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only trading bot monitor agent")
    parser.add_argument("--telegram", action="store_true", help="Send summaries to Telegram")
    parser.add_argument("--once", action="store_true", help="Run one scan and emit one summary")
    parser.add_argument("--poll-sec", type=int, default=30, help="Log polling interval in seconds")
    parser.add_argument("--summary-sec", type=int, default=3600, help="Summary interval in seconds")
    args = parser.parse_args()

    setup_logging()
    global _LOCK_HANDLE
    _LOCK_HANDLE = acquire_instance_lock()
    if _LOCK_HANDLE is None:
        logger.warning("Another monitor_agent instance is already running; exiting.")
        return
    atexit.register(release_instance_lock, _LOCK_HANDLE)
    agent = MonitorAgent(send_telegram=args.telegram)
    try:
        await agent.run(args.poll_sec, args.summary_sec, once=args.once)
    finally:
        release_instance_lock(_LOCK_HANDLE)
        _LOCK_HANDLE = None


if __name__ == "__main__":
    asyncio.run(main())
