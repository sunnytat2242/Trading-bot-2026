from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import TextIO

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"

# Backward-compatible default: the original run_paper.py lock path.
INSTANCE_LOCK_PATH = LOG_DIR / "run_paper.lock"

# Per-service lock-file descriptors. Keyed by service name so a single process
# could (in principle) hold multiple service locks; in practice each long-lived
# script holds exactly one.
_lock_fds: dict[str, TextIO] = {}


def lock_path_for(service: str) -> Path:
    """Return the lock-file path used to enforce one-instance-per-service.

    The default service name is ``"run_paper"`` to preserve the historical
    ``logs/run_paper.lock`` location.
    """
    return LOG_DIR / f"{service}.lock"


def acquire_instance_lock(service: str = "run_paper") -> tuple[bool, str]:
    """Ensure only one process for ``service`` is active at a time.

    Uses a kernel-level advisory exclusive flock on ``logs/<service>.lock``,
    which is race-free across simultaneous process launches.

    Returns:
        (acquired, holder_pid) — ``acquired`` is True if this process now holds
        the lock; if False, ``holder_pid`` is the PID currently recorded in
        the lock file (or ``"unknown"`` if it can't be read).
    """
    if service in _lock_fds:
        return True, str(os.getpid())

    lock_file = lock_path_for(service)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(lock_file, "a+")

    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.seek(0)
        existing_pid = lock_fd.read().strip() or "unknown"
        lock_fd.close()
        return False, existing_pid

    lock_fd.seek(0)
    lock_fd.truncate()
    lock_fd.write(str(os.getpid()))
    lock_fd.flush()
    _lock_fds[service] = lock_fd
    return True, str(os.getpid())


def release_instance_lock(service: str = "run_paper") -> None:
    """Release the singleton process lock for ``service``, if held."""
    lock_fd = _lock_fds.pop(service, None)
    if lock_fd is None:
        return

    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass

    try:
        lock_fd.close()
    except OSError:
        pass
