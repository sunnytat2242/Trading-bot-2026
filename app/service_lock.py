from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Optional, TextIO


PROJECT_ROOT = Path(__file__).resolve().parent.parent
INSTANCE_LOCK_PATH = PROJECT_ROOT / "logs" / "run_paper.lock"

_instance_lock_fd: Optional[TextIO] = None


def acquire_instance_lock() -> tuple[bool, str]:
    """
    Ensure only one run_paper.py process is active at a time.

    Returns:
        (acquired, existing_pid_or_current_pid)
    """
    global _instance_lock_fd
    if _instance_lock_fd is not None:
        return True, str(os.getpid())

    INSTANCE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(INSTANCE_LOCK_PATH, "a+")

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
    _instance_lock_fd = lock_fd
    return True, str(os.getpid())


def release_instance_lock() -> None:
    """Release the singleton process lock, if held."""
    global _instance_lock_fd
    if _instance_lock_fd is None:
        return

    try:
        fcntl.flock(_instance_lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass

    try:
        _instance_lock_fd.close()
    finally:
        _instance_lock_fd = None
