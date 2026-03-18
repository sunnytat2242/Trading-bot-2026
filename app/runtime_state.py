from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any


ET = ZoneInfo("US/Eastern")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
RUNTIME_STATE_PATH = LOG_DIR / "run_paper.state"
BOOTSTRAP_LOG_PATH = LOG_DIR / "run_paper.bootstrap.log"


def write_runtime_state(status: str, **extra: object) -> None:
    """Persist a tiny lifecycle marker for service supervision."""
    payload = {
        "status": status,
        "pid": os.getpid(),
        "updated_at": datetime.now(ET).isoformat(),
    }
    payload.update(extra)
    RUNTIME_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME_STATE_PATH.write_text(json.dumps(payload, sort_keys=True))


def read_runtime_state() -> dict[str, Any] | None:
    """Read the persisted lifecycle marker if present and valid."""
    try:
        return json.loads(RUNTIME_STATE_PATH.read_text())
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        return None


def clear_runtime_state() -> None:
    """Remove lifecycle marker on clean shutdown."""
    try:
        RUNTIME_STATE_PATH.unlink()
    except FileNotFoundError:
        pass


def append_bootstrap_log(message: str) -> None:
    """Write crash/startup breadcrumbs outside the normal logging stack."""
    BOOTSTRAP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(ET).isoformat()
    with BOOTSTRAP_LOG_PATH.open("a") as fh:
        fh.write(f"{timestamp} pid={os.getpid()} {message}\n")
