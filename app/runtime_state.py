from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("US/Eastern")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
DEFAULT_SERVICE_NAME = "run_paper"


def _service_basename(service_name: str = DEFAULT_SERVICE_NAME) -> str:
    normalized = "".join(
        ch if ch.isalnum() or ch in {"_", "-"} else "_"
        for ch in str(service_name or DEFAULT_SERVICE_NAME).strip().lower()
    )
    return normalized or DEFAULT_SERVICE_NAME


def runtime_state_path(service_name: str = DEFAULT_SERVICE_NAME) -> Path:
    return LOG_DIR / f"{_service_basename(service_name)}.state"


def bootstrap_log_path(service_name: str = DEFAULT_SERVICE_NAME) -> Path:
    return LOG_DIR / f"{_service_basename(service_name)}.bootstrap.log"


RUNTIME_STATE_PATH = runtime_state_path()
BOOTSTRAP_LOG_PATH = bootstrap_log_path()


def write_runtime_state(
    status: str,
    *,
    service_name: str = DEFAULT_SERVICE_NAME,
    **extra: object,
) -> None:
    """Persist a tiny lifecycle marker for service supervision."""
    payload = {
        "status": status,
        "service_name": service_name,
        "pid": os.getpid(),
        "updated_at": datetime.now(ET).isoformat(),
    }
    payload.update(extra)
    path = runtime_state_path(service_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True))


def read_runtime_state(service_name: str = DEFAULT_SERVICE_NAME) -> dict[str, Any] | None:
    """Read the persisted lifecycle marker if present and valid."""
    try:
        return json.loads(runtime_state_path(service_name).read_text())
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        return None


def clear_runtime_state(service_name: str = DEFAULT_SERVICE_NAME) -> None:
    """Remove lifecycle marker on clean shutdown."""
    try:
        runtime_state_path(service_name).unlink()
    except FileNotFoundError:
        pass


def append_bootstrap_log(message: str, *, service_name: str = DEFAULT_SERVICE_NAME) -> None:
    """Write crash/startup breadcrumbs outside the normal logging stack."""
    path = bootstrap_log_path(service_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(ET).isoformat()
    with path.open("a") as fh:
        fh.write(f"{timestamp} pid={os.getpid()} {message}\n")
