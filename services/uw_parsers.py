from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def coerce_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        value = value.value
    if hasattr(value, "name") and not isinstance(value, str):
        value = value.name
    return str(value).strip().lower()


def coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    normalized = normalize_text(value)
    if normalized in {"true", "1", "yes", "y"}:
        return True
    if normalized in {"false", "0", "no", "n"}:
        return False
    return None


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def extract_ticker(row: dict[str, Any], *, include_symbol_field: bool = False) -> str:
    keys = ("ticker", "ticker_symbol")
    if include_symbol_field:
        keys = ("symbol", *keys)
    for key in keys:
        value = row.get(key)
        if value in {None, ""}:
            continue
        return str(value).strip().upper()
    return ""


def resolve_strike(row: dict[str, Any]) -> float | None:
    return coerce_float(row.get("strike") or row.get("strike_price") or row.get("exercise_price"))


def row_timestamp(row: dict[str, Any]) -> datetime | None:
    for key in ("timestamp", "occurred_at", "created_at", "executed_at", "trade_time"):
        parsed = parse_timestamp(row.get(key))
        if parsed is not None:
            return parsed
    return None
