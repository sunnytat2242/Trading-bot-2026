from __future__ import annotations

import fcntl
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from config.settings import IndexReactionConfig, settings
from services.uw_parsers import coerce_float as _coerce_float
from services.uw_parsers import extract_ticker
from services.uw_parsers import normalize_text as _normalize_text
from services.uw_parsers import parse_timestamp as _parse_timestamp
from services.uw_parsers import resolve_strike as _resolve_strike
from services.uw_parsers import row_timestamp as _row_timestamp

_ARTIFACT_FILENAME = "uw_index_trade_alerts.json"
_ARCHIVE_FILENAME = "uw_index_trade_alerts_archive.json"
_ALERT_ROW_KEYS = (
    "id",
    "ticker",
    "ticker_symbol",
    "type",
    "strike",
    "strike_price",
    "exercise_price",
    "expiration",
    "expiry",
    "expiration_date",
    "total_premium",
    "side",
    "volume",
    "open_interest",
    "volume_oi_ratio",
    "has_multileg",
    "all_opening_trades",
    "vol_greater_oi",
    "size_greater_oi",
    "total_ask_side_prem",
    "total_bid_side_prem",
    "timestamp",
    "occurred_at",
    "created_at",
    "executed_at",
    "trade_time",
)


def _artifact_path(config: IndexReactionConfig | None = None) -> Path:
    cfg = config or settings.index_reaction
    return Path(cfg.snapshot_directory) / _ARTIFACT_FILENAME


def _archive_path(config: IndexReactionConfig | None = None) -> Path:
    cfg = config or settings.index_reaction
    return Path(cfg.snapshot_directory) / _ARCHIVE_FILENAME


def index_flow_artifact_symbols(config: IndexReactionConfig | None = None) -> tuple[str, ...]:
    cfg = config or settings.index_reaction
    ordered: list[str] = []
    for symbol in (*cfg.symbols, *cfg.spy_context_symbols):
        normalized = str(symbol or "").strip().upper()
        if normalized and normalized not in ordered:
            ordered.append(normalized)
    return tuple(ordered)


def _lock_path(config: IndexReactionConfig | None = None) -> Path:
    return _artifact_path(config).with_suffix(".lock")


def _archive_lock_path(config: IndexReactionConfig | None = None) -> Path:
    return _archive_path(config).with_suffix(".lock")


def _read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    records = payload.get("records")
    return records if isinstance(records, list) else []


def _record_key(row: dict[str, Any]) -> str:
    row_id = str(row.get("id") or "").strip()
    if row_id:
        return row_id
    return "|".join(
        [
            extract_ticker(row),
            str(row.get("type") or "").strip().lower(),
            str(row.get("strike") or row.get("strike_price") or row.get("exercise_price") or ""),
            str(row.get("expiration") or row.get("expiry") or row.get("expiration_date") or ""),
            str(row.get("timestamp") or row.get("occurred_at") or row.get("created_at") or ""),
            str(row.get("total_premium") or ""),
            str(row.get("volume") or ""),
            str(row.get("side") or ""),
        ]
    )


def build_index_flow_record(row: dict[str, Any]) -> dict[str, Any]:
    record = {key: row.get(key) for key in _ALERT_ROW_KEYS if row.get(key) not in {None, ""}}
    record["ticker"] = extract_ticker(row)
    return record


def build_index_alert_record(
    row: dict[str, Any],
    *,
    score: int,
    category: str,
    direction_hint: str,
    option_type: str,
    side: str,
) -> dict[str, Any]:
    record = build_index_flow_record(row)
    record["alert_score"] = int(score)
    record["alert_category"] = str(category)
    record["direction_hint"] = str(direction_hint)
    record["option_type"] = str(option_type)
    record["side"] = str(side)
    return record


def load_index_flow_records(
    *,
    config: IndexReactionConfig | None = None,
    symbols: tuple[str, ...] | None = None,
    newer_than: datetime | None = None,
) -> list[dict[str, Any]]:
    path = _artifact_path(config)
    records = _read_records(path)

    allowed = {symbol.upper() for symbol in (symbols or ())}
    loaded: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        ticker = extract_ticker(record)
        if allowed and ticker not in allowed:
            continue
        timestamp = _row_timestamp(record)
        if timestamp is None:
            continue
        if newer_than is not None and timestamp <= newer_than:
            continue
        loaded.append(record)
    return loaded


def load_index_flow_archive_records(
    *,
    config: IndexReactionConfig | None = None,
    symbols: tuple[str, ...] | None = None,
    newer_than: datetime | None = None,
) -> list[dict[str, Any]]:
    path = _archive_path(config)
    records = _read_records(path)

    allowed = {symbol.upper() for symbol in (symbols or ())}
    loaded: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        ticker = extract_ticker(record)
        if allowed and ticker not in allowed:
            continue
        timestamp = _row_timestamp(record)
        if timestamp is None:
            continue
        if newer_than is not None and timestamp <= newer_than:
            continue
        loaded.append(record)
    return loaded


def load_index_alert_records(
    *,
    config: IndexReactionConfig | None = None,
    symbols: tuple[str, ...] | None = None,
    newer_than: datetime | None = None,
) -> list[dict[str, Any]]:
    return load_index_flow_records(config=config, symbols=symbols, newer_than=newer_than)


def _resolve_record_side(row: dict[str, Any]) -> str:
    explicit = _normalize_text(row.get("side"))
    if explicit in {"ask", "bid", "mid"}:
        return explicit
    ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0
    mid_premium = _coerce_float(row.get("total_mid_side_prem")) or 0.0
    if ask_premium > max(bid_premium, mid_premium):
        return "ask"
    if bid_premium > max(ask_premium, mid_premium):
        return "bid"
    return "mid"


def _timestamp_matches(row: dict[str, Any], target: datetime | str | None) -> bool:
    if target is None:
        return True
    row_ts = _row_timestamp(row)
    target_ts = _parse_timestamp(target)
    if row_ts is None or target_ts is None:
        return False
    return row_ts.astimezone(UTC).replace(microsecond=0) == target_ts.astimezone(UTC).replace(
        microsecond=0
    )


def _float_matches(lhs: float | None, rhs: float | None, *, tolerance: float = 1e-9) -> bool:
    if rhs is None:
        return True
    if lhs is None:
        return False
    return abs(lhs - rhs) <= tolerance


def find_matching_index_alert_record(
    *,
    symbol: str,
    config: IndexReactionConfig | None = None,
    timestamp: datetime | str | None = None,
    expiration: str | None = None,
    strike: float | None = None,
    option_type: str | None = None,
    total_premium: float | None = None,
    side: str | None = None,
    search_archive: bool = True,
) -> dict[str, Any] | None:
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_symbol:
        return None

    candidate_groups = [load_index_alert_records(config=config, symbols=(normalized_symbol,))]
    if search_archive:
        candidate_groups.append(
            load_index_flow_archive_records(config=config, symbols=(normalized_symbol,))
        )

    normalized_option_type = _normalize_text(option_type) if option_type else ""
    normalized_expiration = str(expiration or "").strip()
    normalized_side = _normalize_text(side) if side else ""
    normalized_premium = float(total_premium) if total_premium is not None else None

    for records in candidate_groups:
        for record in records:
            if extract_ticker(record) != normalized_symbol:
                continue
            if not _timestamp_matches(record, timestamp):
                continue
            if normalized_expiration:
                record_expiration = str(
                    record.get("expiration")
                    or record.get("expiry")
                    or record.get("expiration_date")
                    or ""
                ).strip()
                if record_expiration != normalized_expiration:
                    continue
            if (
                normalized_option_type
                and _normalize_text(record.get("type")) != normalized_option_type
            ):
                continue
            if strike is not None and not _float_matches(
                _resolve_strike(record),
                float(strike),
            ):
                continue
            if normalized_premium is not None and not _float_matches(
                _coerce_float(record.get("total_premium")),
                normalized_premium,
                tolerance=0.5,
            ):
                continue
            if normalized_side and _resolve_record_side(record) != normalized_side:
                continue
            return record
    return None


def summarize_index_flow_artifact(
    *,
    config: IndexReactionConfig | None = None,
    symbols: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    cfg = config or settings.index_reaction
    path = _artifact_path(cfg)
    records = load_index_flow_records(config=cfg, symbols=symbols)
    per_symbol: dict[str, int] = {}
    latest_timestamp: datetime | None = None
    latest_by_symbol: dict[str, str] = {}

    for record in records:
        ticker = extract_ticker(record)
        if not ticker:
            continue
        per_symbol[ticker] = per_symbol.get(ticker, 0) + 1
        timestamp = _row_timestamp(record)
        if timestamp is not None:
            current_latest = latest_by_symbol.get(ticker)
            if current_latest:
                current_latest_dt = datetime.fromisoformat(current_latest)
            else:
                current_latest_dt = None
            if current_latest_dt is None or timestamp > current_latest_dt:
                latest_by_symbol[ticker] = timestamp.isoformat()
            if latest_timestamp is None or timestamp > latest_timestamp:
                latest_timestamp = timestamp

    return {
        "path": str(path),
        "exists": path.exists(),
        "record_count": len(records),
        "latest_timestamp": latest_timestamp.isoformat() if latest_timestamp is not None else "",
        "per_symbol": dict(sorted(per_symbol.items())),
        "latest_by_symbol": dict(sorted(latest_by_symbol.items())),
    }


def summarize_index_flow_archive(
    *,
    config: IndexReactionConfig | None = None,
    symbols: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    cfg = config or settings.index_reaction
    path = _archive_path(cfg)
    records = load_index_flow_archive_records(config=cfg, symbols=symbols)
    per_symbol: dict[str, int] = {}
    latest_timestamp: datetime | None = None
    latest_by_symbol: dict[str, str] = {}

    for record in records:
        ticker = extract_ticker(record)
        if not ticker:
            continue
        per_symbol[ticker] = per_symbol.get(ticker, 0) + 1
        timestamp = _row_timestamp(record)
        if timestamp is not None:
            current_latest = latest_by_symbol.get(ticker)
            current_latest_dt = datetime.fromisoformat(current_latest) if current_latest else None
            if current_latest_dt is None or timestamp > current_latest_dt:
                latest_by_symbol[ticker] = timestamp.isoformat()
            if latest_timestamp is None or timestamp > latest_timestamp:
                latest_timestamp = timestamp

    return {
        "path": str(path),
        "exists": path.exists(),
        "record_count": len(records),
        "latest_timestamp": latest_timestamp.isoformat() if latest_timestamp is not None else "",
        "per_symbol": dict(sorted(per_symbol.items())),
        "latest_by_symbol": dict(sorted(latest_by_symbol.items())),
    }


def persist_index_flow_records(
    records: list[dict[str, Any]],
    *,
    config: IndexReactionConfig | None = None,
    now: datetime | None = None,
) -> int:
    if not records:
        return 0

    cfg = config or settings.index_reaction
    allowed = set(index_flow_artifact_symbols(cfg))
    normalized_new = [
        record
        for record in records
        if isinstance(record, dict)
        and extract_ticker(record) in allowed
        and _row_timestamp(record) is not None
    ]
    if not normalized_new:
        return 0

    path = _artifact_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = [
                record
                for record in _read_records(path)
                if isinstance(record, dict)
                and extract_ticker(record) in allowed
                and _row_timestamp(record) is not None
            ]
            deduped: dict[str, dict[str, Any]] = {}
            for record in [*existing, *normalized_new]:
                deduped[_record_key(record)] = record

            ordered = sorted(
                deduped.values(),
                key=lambda row: _row_timestamp(row) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            kept: list[dict[str, Any]] = []
            keep_keys: set[str] = set()
            min_per_symbol = max(int(cfg.artifact_min_records_per_symbol), 1)
            max_total = max(int(cfg.artifact_max_total_records), min_per_symbol)
            grouped_by_symbol: dict[str, list[dict[str, Any]]] = {}
            for record in ordered:
                grouped_by_symbol.setdefault(extract_ticker(record), []).append(record)
            for ticker in allowed:
                for record in grouped_by_symbol.get(ticker, [])[:min_per_symbol]:
                    key = _record_key(record)
                    if key in keep_keys:
                        continue
                    kept.append(record)
                    keep_keys.add(key)
            if len(kept) < max_total:
                for record in ordered:
                    key = _record_key(record)
                    if key in keep_keys:
                        continue
                    kept.append(record)
                    keep_keys.add(key)
                    if len(kept) >= max_total:
                        break
            kept.sort(
                key=lambda row: _row_timestamp(row) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )

            payload = {
                "updated_at": (now or datetime.now(UTC)).isoformat(),
                "records": kept,
            }
            temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            temp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temp_path, path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return len(normalized_new)


def persist_index_flow_archive_records(
    records: list[dict[str, Any]],
    *,
    config: IndexReactionConfig | None = None,
    now: datetime | None = None,
) -> int:
    if not records:
        return 0

    cfg = config or settings.index_reaction
    allowed = set(index_flow_artifact_symbols(cfg))
    normalized_new = [
        record
        for record in records
        if isinstance(record, dict)
        and extract_ticker(record) in allowed
        and _row_timestamp(record) is not None
    ]
    if not normalized_new:
        return 0

    path = _archive_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _archive_lock_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = [
                record
                for record in _read_records(path)
                if isinstance(record, dict)
                and extract_ticker(record) in allowed
                and _row_timestamp(record) is not None
            ]
            deduped: dict[str, dict[str, Any]] = {}
            for record in [*existing, *normalized_new]:
                deduped[_record_key(record)] = record

            kept = sorted(
                deduped.values(),
                key=lambda row: _row_timestamp(row) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )

            payload = {
                "updated_at": (now or datetime.now(UTC)).isoformat(),
                "records": kept,
            }
            temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            temp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temp_path, path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return len(normalized_new)


def persist_index_alert_records(
    records: list[dict[str, Any]],
    *,
    config: IndexReactionConfig | None = None,
    now: datetime | None = None,
) -> int:
    return persist_index_flow_records(records, config=config, now=now)
