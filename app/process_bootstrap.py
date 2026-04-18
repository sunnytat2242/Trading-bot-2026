from __future__ import annotations

import atexit
import faulthandler
import logging
import logging.handlers
import signal
import sys
import traceback
from pathlib import Path

from app.runtime_state import append_bootstrap_log


def configure_process_logging(log_file: Path) -> None:
    """Configure the canonical runtime logger for the trading process."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=(
            ([logging.StreamHandler()] if sys.stdout.isatty() else [])
            + [
                logging.handlers.RotatingFileHandler(
                    log_file,
                    maxBytes=10 * 1024 * 1024,
                    backupCount=5,
                ),
            ]
        ),
    )


def install_process_guards(*, service_name: str = "run_paper") -> None:
    """Install atexit, fault, signal, and excepthook breadcrumbs."""
    atexit.register(lambda: append_bootstrap_log("process: atexit", service_name=service_name))
    append_bootstrap_log("process: logging configured", service_name=service_name)
    faulthandler.enable()

    def _bootstrap_signal_handler(signum, _frame):
        try:
            signame = signal.Signals(signum).name
        except Exception:
            signame = str(signum)
        append_bootstrap_log(
            f"process: received signal {signame}",
            service_name=service_name,
        )
        raise SystemExit(128 + signum)

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _bootstrap_signal_handler)

    def _bootstrap_excepthook(exc_type, exc_value, exc_tb):
        append_bootstrap_log(
            "process: unhandled exception\n"
            + "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
            service_name=service_name,
        )
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _bootstrap_excepthook
