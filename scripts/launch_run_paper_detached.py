#!/usr/bin/env python3
"""
Detached launcher for run_paper.py.

Creates a proper background daemon process so the trading bot is not tied to
the lifecycle of the shell that launched it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 5:
        print(
            "usage: launch_run_paper_detached.py <python> <script> <stdout_log> <stderr_log>",
            file=sys.stderr,
        )
        return 2

    python_bin, script_path, stdout_log, stderr_log = sys.argv[1:]

    # First fork: let parent exit immediately.
    pid = os.fork()
    if pid > 0:
        print(pid)
        return 0

    os.setsid()

    # Second fork: prevent reacquiring a controlling terminal.
    pid = os.fork()
    if pid > 0:
        os._exit(0)

    os.chdir(str(Path(script_path).resolve().parent.parent))
    os.umask(0)

    with open("/dev/null", "rb", buffering=0) as devnull_in, open(
        stdout_log, "ab", buffering=0
    ) as stdout_fh, open(stderr_log, "ab", buffering=0) as stderr_fh:
        os.dup2(devnull_in.fileno(), 0)
        os.dup2(stdout_fh.fileno(), 1)
        os.dup2(stderr_fh.fileno(), 2)

        os.execv(python_bin, [python_bin, script_path])

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
