"""
Master scheduler — daily lifecycle orchestrator for the trading bot.

Launched by macOS launchd before 6:30 AM local time on weekdays.
Manages: pre-market prep → launch trading bot → monitor → shutdown.

Usage (standalone):
    python scripts/scheduler.py

Usage (launchd):
    Configured in ~/Library/LaunchAgents/com.tradingbot.scheduler.plist
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time as time_module
from datetime import datetime, time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ---- Path setup ----
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.runtime_state import read_runtime_state
from app.service_lock import INSTANCE_LOCK_PATH, lock_path_for
from config.settings import settings
from core.clock import market_clock
from monitoring.telegram_text import sanitize_telegram_text

logger = logging.getLogger("scheduler")

# ---- Global state for signal handling ----
_shutdown_requested = False
_trading_proc: subprocess.Popen | None = None
_index_reaction_proc: subprocess.Popen | None = None
_monitor_proc: subprocess.Popen | None = None
_zero_dte_proc: subprocess.Popen | None = None


class _AdoptedProcessHandle:
    """Minimal process-like wrapper for an already-running trading runtime."""

    def __init__(self, pid: int):
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if _is_pid_running(self.pid):
            return None
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        try:
            os.kill(self.pid, signal.SIGTERM)
        except OSError:
            self.returncode = self.returncode or 0

    def kill(self) -> None:
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            self.returncode = self.returncode or 0

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time_module.monotonic() + timeout
        while True:
            result = self.poll()
            if result is not None:
                return result
            if deadline is not None and time_module.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(cmd=f"pid {self.pid}", timeout=timeout)
            time_module.sleep(0.1)


# ---------------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------------


def handle_sigterm(signum, frame):
    """Handle SIGTERM from launchd for graceful shutdown."""
    global _shutdown_requested
    logger.info("SIGTERM received — requesting shutdown")
    _shutdown_requested = True
    if _trading_proc is not None and _trading_proc.poll() is None:
        logger.info("Terminating trading bot subprocess...")
        _trading_proc.terminate()
    if _index_reaction_proc is not None and _index_reaction_proc.poll() is None:
        logger.info("Terminating index reaction subprocess...")
        _index_reaction_proc.terminate()
    if _monitor_proc is not None and _monitor_proc.poll() is None:
        logger.info("Terminating monitor agent subprocess...")
        _monitor_proc.terminate()


signal.signal(signal.SIGTERM, handle_sigterm)


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _format_review_for_telegram(report_md: str, trade_date: str) -> str:
    """Convert the markdown daily report into Telegram HTML."""
    import html as _html

    section_icons = {
        "Summary": "\U0001f4ca",
        "Biggest Mistake": "\U0001f534",
        "Missed Opportunity": "\U0001f7e1",
        "Recommendation": "\U0001f4a1",
        "Risk": "⚠️",
    }

    lines = report_md.splitlines()
    out: list[str] = [f"\U0001f4ca <b>Daily Review — {trade_date}</b>\n"]
    current_section = None

    for line in lines:
        if line.startswith("## "):
            current_section = line[3:].strip()
            icon = section_icons.get(current_section, "•")
            out.append(f"\n{icon} <b>{_html.escape(current_section)}</b>")
        elif line.startswith("# "):
            pass  # skip h1 title, already in header
        elif line.startswith("- "):
            out.append(f"  • {_html.escape(line[2:])}")
        elif line.strip():
            # Body text — wrap long recommendation/risk paragraphs in italic
            if current_section in ("Recommendation", "Risk"):
                out.append(f"<i>{_html.escape(line)}</i>")
            else:
                out.append(_html.escape(line))

    text = "\n".join(out)
    # Telegram HTML max is 4096 chars; trim at last newline before limit
    if len(text) > 4000:
        text = text[:4000].rsplit("\n", 1)[0] + "\n…"
    return text


async def _send_telegram_html(text: str) -> None:
    """Send an HTML-formatted message to Telegram. Fire-and-forget."""
    if not settings.telegram.enabled or not settings.telegram.bot_token:
        logger.info("[telegram-skip] %s", text[:80])
        return
    try:
        import telegram as tg

        bot = tg.Bot(token=settings.telegram.bot_token)
        await bot.send_message(
            chat_id=settings.telegram.chat_id,
            text=text,
            parse_mode="HTML",
        )
        logger.debug("Telegram HTML sent (%d chars)", len(text))
    except Exception as e:
        logger.warning("Telegram HTML send failed: %s", e)


async def send_telegram(text: str) -> None:
    """Send a message to Telegram. Fire-and-forget, don't crash on failure."""
    safe_text = sanitize_telegram_text(text)
    if not settings.telegram.enabled or not settings.telegram.bot_token:
        logger.info(f"[telegram-skip] {safe_text}")
        return
    try:
        import telegram as tg

        bot = tg.Bot(token=settings.telegram.bot_token)
        await bot.send_message(chat_id=settings.telegram.chat_id, text=safe_text)
        logger.debug(f"Telegram sent: {safe_text[:80]}")
    except Exception as e:
        logger.warning(f"Telegram send failed: {e}")


async def _run_captured_command(
    command: list[str],
    *,
    timeout: int,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess without blocking the scheduler event loop."""
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return (
        int(proc.returncode or 0),
        stdout_bytes.decode(errors="replace"),
        stderr_bytes.decode(errors="replace"),
    )


async def wait_until_et(time_str: str) -> None:
    """Sleep until the given ET time (e.g., '07:50'). If already past, return immediately."""
    hour, minute = map(int, time_str.split(":"))
    target_time = time(hour, minute)

    while True:
        now = market_clock.now_et()
        if now.time() >= target_time:
            return
        # Compute seconds until target
        target_dt = now.replace(
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
        remaining = (target_dt - now).total_seconds()
        if remaining <= 0:
            return
        # Sleep in chunks so we can respond to shutdown signals
        sleep_sec = min(remaining, 30)
        logger.debug(f"Waiting until {time_str} ET — {remaining:.0f}s remaining")
        await asyncio.sleep(sleep_sec)
        if _shutdown_requested:
            return


async def wait_until(dt: datetime) -> None:
    """Sleep until the given datetime. If already past, return immediately."""
    while True:
        now = market_clock.now_et()
        remaining = (dt - now).total_seconds()
        if remaining <= 0:
            return
        sleep_sec = min(remaining, 30)
        logger.debug(f"Waiting until {dt.strftime('%H:%M')} ET — {remaining:.0f}s remaining")
        await asyncio.sleep(sleep_sec)
        if _shutdown_requested:
            return


def _resolve_trading_launch_time(now: datetime | None = None) -> datetime:
    """Resolve when the trading bot should launch for the current scheduler run.

    If the scheduler starts or restarts during today's active trading window,
    return `now` so the bot is relaunched immediately instead of waiting for
    the next market open (which would be tomorrow).
    """
    now_et = market_clock.to_et(now or market_clock.now_et())
    launch_buffer_min = settings.scheduler.trading_start_buffer_min
    today_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    today_launch = today_open - timedelta(minutes=launch_buffer_min)
    today_close = get_close_time()
    today_buffer_end = today_close + timedelta(minutes=settings.scheduler.post_close_buffer_min)

    if market_clock.is_trading_day(now_et.date()):
        if now_et < today_launch:
            return today_launch
        if now_et <= today_buffer_end:
            return now_et

    next_open = market_clock.next_market_open(now_et)
    return next_open - timedelta(minutes=launch_buffer_min)


async def check_ibkr_reachable() -> bool:
    """TCP socket test to IBKR TWS. Returns True if connectable."""
    host = settings.ibkr.host
    port = settings.ibkr.port
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=5,
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (TimeoutError, OSError):
        return False


def _is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _looks_like_run_paper_process(pid: int) -> bool:
    return _looks_like_script_process(pid, "scripts/run_paper.py")


def _looks_like_index_reaction_process(pid: int) -> bool:
    return _looks_like_script_process(pid, "scripts/run_index_reaction.py")


def _looks_like_script_process(pid: int, script_fragment: str) -> bool:
    try:
        command = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="],
            text=True,
        ).strip()
    except (subprocess.SubprocessError, OSError):
        return False
    return script_fragment in command


def _read_pid_from_lock_file(path: Path = INSTANCE_LOCK_PATH) -> int | None:
    try:
        raw = path.read_text().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return None

    if not raw.isdigit():
        return None
    pid = int(raw)
    return pid if _is_pid_running(pid) else None


def _find_active_trading_runtime_pid(*, exclude_pid: int | None = None) -> int | None:
    state = read_runtime_state() or {}
    state_pid = state.get("pid")
    if (
        isinstance(state_pid, int)
        and state_pid != exclude_pid
        and _is_pid_running(state_pid)
        and _looks_like_run_paper_process(state_pid)
    ):
        return state_pid
    if isinstance(state_pid, str) and state_pid.isdigit():
        pid = int(state_pid)
        if pid != exclude_pid and _is_pid_running(pid) and _looks_like_run_paper_process(pid):
            return pid

    lock_pid = _read_pid_from_lock_file()
    if lock_pid is not None and lock_pid != exclude_pid and _looks_like_run_paper_process(lock_pid):
        return lock_pid
    return None


def _adopt_existing_runtime(*, exclude_pid: int | None = None) -> _AdoptedProcessHandle | None:
    active_pid = _find_active_trading_runtime_pid(exclude_pid=exclude_pid)
    if active_pid is None:
        return None
    logger.warning(
        "Trading runtime already active (pid %s) — adopting existing instance",
        active_pid,
    )
    return _AdoptedProcessHandle(active_pid)


def _find_active_index_reaction_pid(*, exclude_pid: int | None = None) -> int | None:
    state = read_runtime_state(service_name="index_reaction") or {}
    state_pid = state.get("pid")
    if (
        isinstance(state_pid, int)
        and state_pid != exclude_pid
        and _is_pid_running(state_pid)
        and _looks_like_index_reaction_process(state_pid)
    ):
        return state_pid
    if isinstance(state_pid, str) and state_pid.isdigit():
        pid = int(state_pid)
        if pid != exclude_pid and _is_pid_running(pid) and _looks_like_index_reaction_process(pid):
            return pid

    lock_pid = _read_pid_from_lock_file(lock_path_for("index_reaction"))
    if (
        lock_pid is not None
        and lock_pid != exclude_pid
        and _looks_like_index_reaction_process(lock_pid)
    ):
        return lock_pid
    return None


def _adopt_existing_index_reaction_runtime(
    *,
    exclude_pid: int | None = None,
) -> _AdoptedProcessHandle | None:
    active_pid = _find_active_index_reaction_pid(exclude_pid=exclude_pid)
    if active_pid is None:
        return None
    logger.warning(
        "Index reaction runtime already active (pid %s) — adopting existing instance",
        active_pid,
    )
    return _AdoptedProcessHandle(active_pid)


async def launch_trading_bot() -> subprocess.Popen:
    """Launch run_paper.py as a subprocess, logging stdout/stderr to file."""
    global _trading_proc

    proc = _adopt_existing_runtime()
    if proc is not None:
        _trading_proc = proc  # type: ignore[assignment]
        return proc  # type: ignore[return-value]

    python = PROJECT_DIR / ".venv" / "bin" / "python"
    script = PROJECT_DIR / "scripts" / "run_paper.py"
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "run_paper.log"

    logger.info(f"Launching: {python} {script}")
    logger.info(f"Log file: {log_file}")

    fh = open(log_file, "a")  # noqa: ASYNC101
    proc = subprocess.Popen(  # noqa: ASYNC101
        [str(python), str(script)],
        stdout=fh,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_DIR),
    )
    _trading_proc = proc
    logger.info(f"Trading bot started — PID {proc.pid}")
    return proc


async def launch_index_reaction_engine() -> subprocess.Popen:
    """Launch the standalone index reaction runtime as a supervised subprocess."""
    global _index_reaction_proc

    proc = _adopt_existing_index_reaction_runtime()
    if proc is not None:
        _index_reaction_proc = proc  # type: ignore[assignment]
        return proc  # type: ignore[return-value]

    python = PROJECT_DIR / ".venv" / "bin" / "python"
    script = PROJECT_DIR / "scripts" / "run_index_reaction.py"
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "index_reaction.log"

    logger.info(f"Launching: {python} {script}")
    logger.info(f"Index reaction log file: {log_file}")

    fh = open(log_file, "a")  # noqa: ASYNC101
    proc = subprocess.Popen(  # noqa: ASYNC101
        [str(python), str(script)],
        stdout=fh,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_DIR),
    )
    _index_reaction_proc = proc
    logger.info(f"Index reaction runtime started — PID {proc.pid}")
    return proc


async def launch_zero_dte_session(*, dry_run: bool = True) -> subprocess.Popen:
    """Launch run_zero_dte_session.py as a subprocess."""
    global _zero_dte_proc

    python = PROJECT_DIR / ".venv" / "bin" / "python"
    script = PROJECT_DIR / "scripts" / "run_zero_dte_session.py"
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "zero_dte_session.log"

    cmd = [
        str(python),
        str(script),
        "--symbols",
        "SPY,QQQ,IWM,TSLA,NVDA,AAPL,META,AMD,SOFI,SMCI,MU,COIN",
        "--max-positions",
        "2",
    ]
    if dry_run:
        cmd.append("--dry-run")

    logger.info(f"Launching 0DTE session: {' '.join(cmd)}")
    logger.info(f"0DTE log file: {log_file}")

    fh = open(log_file, "a")  # noqa: ASYNC101
    proc = subprocess.Popen(  # noqa: ASYNC101
        cmd,
        stdout=fh,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_DIR),
    )
    _zero_dte_proc = proc
    logger.info(f"0DTE session started — PID {proc.pid}")
    return proc


async def launch_monitor_agent() -> subprocess.Popen:
    """Launch the read-only monitor agent as a subprocess."""
    global _monitor_proc

    python = PROJECT_DIR / ".venv" / "bin" / "python"
    script = PROJECT_DIR / "scripts" / "monitor_agent.py"
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "monitor_agent.log"

    logger.info(f"Launching: {python} {script} --telegram")
    logger.info(f"Monitor log file: {log_file}")

    fh = open(log_file, "a")  # noqa: ASYNC101
    proc = subprocess.Popen(  # noqa: ASYNC101
        [str(python), str(script), "--telegram"],
        stdout=fh,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_DIR),
    )
    _monitor_proc = proc
    logger.info(f"Monitor agent started — PID {proc.pid}")
    return proc


def get_close_time() -> datetime:
    """Get today's market close time as a datetime in ET.

    Returns 13:00 ET on early-close days, 16:00 ET otherwise.
    """
    now = market_clock.now_et()
    if market_clock.is_early_close():
        close_t = time(13, 0)
    else:
        close_t = time(16, 0)
    return now.replace(hour=close_t.hour, minute=close_t.minute, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------


async def main() -> None:
    """Full daily lifecycle: check → prep → launch → monitor → shutdown."""

    # 1. Check if trading day
    if not market_clock.is_trading_day():
        logger.info("Not a trading day — exiting")
        return

    # 2. Startup alert
    await send_telegram("\u2600\ufe0f Scheduler starting...")
    logger.info("Scheduler starting for trading day %s", market_clock.today_et())

    # 3. Wait until pre_market_start time
    pre_market_time = settings.scheduler.pre_market_start
    logger.info(f"Waiting until {pre_market_time} ET for pre-market prep")
    await wait_until_et(pre_market_time)
    if _shutdown_requested:
        return

    # 4. Run pre-market prep
    await send_telegram("\ud83d\udcca Running pre-market intelligence...")
    logger.info("Starting pre-market prep")
    try:
        from db.connection import db
        from scripts.pre_market_prep import run as pre_market_run
        from scripts.pre_market_prep import send_briefing

        await db.init()
        briefing = await pre_market_run()
        await send_briefing(briefing)
        await db.close()
        logger.info("Pre-market prep complete")
    except Exception as e:
        logger.exception(f"Pre-market prep failed: {e}")
        await send_telegram(f"\u26a0\ufe0f Pre-market prep failed: {e}")
        # Continue — the trading bot can still run without the briefing

    if _shutdown_requested:
        return

    # 5. Wait until trading_start_buffer_min before market open
    now_et = market_clock.now_et()
    launch_time = _resolve_trading_launch_time(now_et)
    if launch_time <= now_et:
        logger.info(
            "Trading window already active at %s ET — launching bot immediately",
            now_et.strftime("%H:%M"),
        )
    else:
        open_time = market_clock.next_market_open(now_et)
        logger.info(
            f"Market opens at {open_time.strftime('%H:%M')} ET — "
            f"launching bot at {launch_time.strftime('%H:%M')} ET"
        )
    await wait_until(launch_time)
    if _shutdown_requested:
        return

    # 6. Verify broker-specific prerequisites
    if settings.broker == "ibkr":
        logger.info(f"Checking IBKR TWS at {settings.ibkr.host}:{settings.ibkr.port}")
        if not await check_ibkr_reachable():
            await send_telegram("\ud83d\udea8 IBKR TWS not reachable! Start TWS manually.")
            logger.warning("IBKR TWS not reachable — retrying for 10 minutes")
            connected = False
            for _ in range(10):
                if _shutdown_requested:
                    return
                await asyncio.sleep(60)
                if await check_ibkr_reachable():
                    await send_telegram("\u2705 IBKR TWS connected")
                    logger.info("IBKR TWS connected after retry")
                    connected = True
                    break
            if not connected:
                await send_telegram("\u274c IBKR TWS unreachable after 10 min. Aborting.")
                logger.error("IBKR TWS unreachable — aborting")
                return
        else:
            logger.info("IBKR TWS reachable")
    else:
        logger.info(
            "Skipping IBKR TWS reachability check for broker=%s",
            settings.broker or "auto",
        )

    if _shutdown_requested:
        return

    # 7. Launch trading bot + index reaction runtime + read-only monitor agent + 0DTE session
    await send_telegram("\ud83d\ude80 Launching trading bot...")
    proc = await launch_trading_bot()
    index_proc = None
    if settings.index_reaction.enabled and settings.index_reaction.runtime_enabled:
        index_proc = await launch_index_reaction_engine()
    monitor_proc = await launch_monitor_agent()
    zero_dte_proc = await launch_zero_dte_session(dry_run=False)
    # 8. Monitor subprocesses during market hours
    restart_count = 0
    index_restart_count = 0
    while not _shutdown_requested:
        close_time = get_close_time()
        buffer_end = close_time + timedelta(minutes=settings.scheduler.post_close_buffer_min)

        if market_clock.now_et() > buffer_end:
            logger.info("Post-close buffer elapsed — ending monitoring loop")
            break

        # Check subprocess health
        if proc.poll() is not None:
            exit_code = proc.returncode
            adopted_proc = _adopt_existing_runtime(exclude_pid=proc.pid)
            if adopted_proc is not None:
                logger.warning(
                    "Trading bot launcher exited with code %s — continuing with adopted "
                    "runtime pid %s",
                    exit_code,
                    adopted_proc.pid,
                )
                proc = adopted_proc
                continue
            logger.warning(f"Trading bot exited with code {exit_code}")
            if restart_count < settings.scheduler.max_restart_attempts:
                restart_count += 1
                await send_telegram(
                    f"\u26a0\ufe0f Trading bot crashed (exit {exit_code}). "
                    f"Restarting ({restart_count}/{settings.scheduler.max_restart_attempts})..."
                )
                logger.info(f"Restarting trading bot (attempt {restart_count})")
                await asyncio.sleep(30)
                if _shutdown_requested:
                    break
                proc = await launch_trading_bot()
            else:
                await send_telegram(
                    f"\ud83d\udea8 Trading bot crashed {restart_count} times. Giving up."
                )
                logger.error(f"Trading bot crashed {restart_count} times — giving up")
                break

        if index_proc is not None and index_proc.poll() is not None:
            exit_code = index_proc.returncode
            adopted_index_proc = _adopt_existing_index_reaction_runtime(exclude_pid=index_proc.pid)
            if adopted_index_proc is not None:
                logger.warning(
                    "Index reaction launcher exited with code %s — continuing with adopted "
                    "runtime pid %s",
                    exit_code,
                    adopted_index_proc.pid,
                )
                index_proc = adopted_index_proc
                continue
            logger.warning("Index reaction runtime exited with code %s", exit_code)
            if index_restart_count < settings.scheduler.max_restart_attempts:
                index_restart_count += 1
                await send_telegram(
                    f"\u26a0\ufe0f Index reaction engine crashed (exit {exit_code}). "
                    f"Restarting ({index_restart_count}/{settings.scheduler.max_restart_attempts})..."
                )
                logger.info(
                    "Restarting index reaction engine (attempt %s)",
                    index_restart_count,
                )
                await asyncio.sleep(15)
                if _shutdown_requested:
                    break
                index_proc = await launch_index_reaction_engine()
            else:
                await send_telegram(
                    f"\ud83d\udea8 Index reaction engine crashed {index_restart_count} times. "
                    f"Leaving it offline."
                )
                logger.error(
                    "Index reaction crashed %s times — leaving it offline",
                    index_restart_count,
                )
                index_proc = subprocess.Popen(["/usr/bin/true"])  # noqa: ASYNC101

        if monitor_proc.poll() is not None:
            logger.warning(
                "Monitor agent exited with code %s — continuing without monitor",
                monitor_proc.returncode,
            )
            monitor_proc = subprocess.Popen(["/usr/bin/true"])  # noqa: ASYNC101

        if zero_dte_proc.poll() is not None:
            logger.info(
                "0DTE session exited with code %s (self-terminates after 15:30 ET)",
                zero_dte_proc.returncode,
            )
            zero_dte_proc = subprocess.Popen(["/usr/bin/true"])  # noqa: ASYNC101
        await asyncio.sleep(60)

    # 9. Graceful shutdown of trading bot + monitor agent
    if proc.poll() is None:
        await send_telegram("\ud83d\udd04 Market closed. Shutting down trading bot...")
        logger.info("Terminating trading bot subprocess")
        proc.terminate()
        try:
            proc.wait(timeout=30)
            logger.info(f"Trading bot exited cleanly (code {proc.returncode})")
        except subprocess.TimeoutExpired:
            logger.warning("Trading bot did not exit within 30s — killing")
            proc.kill()
            proc.wait()

    if index_proc is not None and index_proc.poll() is None:
        logger.info("Terminating index reaction subprocess")
        index_proc.terminate()
        try:
            index_proc.wait(timeout=20)
            logger.info(
                "Index reaction exited cleanly (code %s)",
                index_proc.returncode,
            )
        except subprocess.TimeoutExpired:
            logger.warning("Index reaction did not exit within 20s — killing")
            index_proc.kill()
            index_proc.wait()

    if monitor_proc.poll() is None:
        logger.info("Terminating monitor agent subprocess")
        monitor_proc.terminate()
        try:
            monitor_proc.wait(timeout=15)
            logger.info(f"Monitor agent exited cleanly (code {monitor_proc.returncode})")
        except subprocess.TimeoutExpired:
            logger.warning("Monitor agent did not exit within 15s — killing")
            monitor_proc.kill()
            monitor_proc.wait()

    if zero_dte_proc.poll() is None:
        logger.info("Terminating 0DTE session subprocess")
        zero_dte_proc.terminate()
        try:
            zero_dte_proc.wait(timeout=15)
            logger.info(f"0DTE session exited cleanly (code {zero_dte_proc.returncode})")
        except subprocess.TimeoutExpired:
            logger.warning("0DTE session did not exit within 15s — killing")
            zero_dte_proc.kill()
            zero_dte_proc.wait()
    # 10. Export today's data for the review agent
    from datetime import date as _date

    _review_agent_root = PROJECT_DIR.parent / "review_agent--2026" / "review_agent--2026"
    _review_agent_python = _review_agent_root / ".venv" / "bin" / "python"
    _trade_date = _date.today().isoformat()
    _date_data_path = str(_review_agent_root / "data" / _trade_date)
    _date_report_path = str(_review_agent_root / "reports" / _trade_date)

    logger.info("Running post-market export for review agent...")
    _export_ok = False
    try:
        export_returncode, _export_stdout, export_stderr = await _run_captured_command(
            [sys.executable, str(PROJECT_DIR / "scripts" / "export_to_review_agent.py")],
            timeout=180,
            cwd=PROJECT_DIR,
        )
        if export_returncode == 0:
            logger.info("Export to review agent complete")
            _export_ok = True
        else:
            logger.error(
                "Export to review agent failed (code %s): %s",
                export_returncode,
                export_stderr[-2000:] if export_stderr else "",
            )
    except TimeoutError:
        logger.error("Export to review agent timed out after 180s")
    except Exception as exc:
        logger.error("Export to review agent error: %s", exc)

    # 11. Run daily review pipeline
    _report_path = None
    if _export_ok and _review_agent_python.exists():
        logger.info("Running daily review pipeline...")
        _review_env = {
            **os.environ,
            "DATA_PATH": _date_data_path,
            "REPORT_PATH": _date_report_path,
            "PYTHONPATH": str(_review_agent_root / "src"),
        }
        try:
            review_returncode, _review_stdout, review_stderr = await _run_captured_command(
                [str(_review_agent_python), "-m", "strategy_lab.jobs"],
                timeout=180,
                cwd=_review_agent_root,
                env=_review_env,
            )
            if review_returncode == 0:
                _report_path = Path(_date_report_path) / "daily_strategy_report.md"
                logger.info("Review pipeline complete → %s", _report_path)
            else:
                logger.error(
                    "Review pipeline failed (code %s): %s",
                    review_returncode,
                    review_stderr[-2000:] if review_stderr else "",
                )
        except TimeoutError:
            logger.error("Review pipeline timed out after 180s")
        except Exception as exc:
            logger.error("Review pipeline error: %s", exc)

    # 12. Publish review to Telegram
    if _report_path and _report_path.exists():
        try:
            _report_text = _report_path.read_text(encoding="utf-8")
            _tg_msg = _format_review_for_telegram(_report_text, _trade_date)
            await _send_telegram_html(_tg_msg)
            logger.info("Review published to Telegram")
        except Exception as exc:
            logger.error("Failed to publish review to Telegram: %s", exc)

    # 13. Day complete
    await send_telegram("\u2705 Day complete. Scheduler shutting down.")
    logger.info("Scheduler shutting down — day complete")


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    """Configure logging with rotating file handler and stdout."""
    log_dir = PROJECT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "scheduler.log"

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Rotating file handler: 5 MB, 3 backups
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.DEBUG)

    # Stdout handler for manual testing / launchd stdout capture
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    setup_logging()
    logger.info("=" * 60)
    logger.info("Scheduler entry point")
    logger.info("=" * 60)
    asyncio.run(main())
