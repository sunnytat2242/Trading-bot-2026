from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from config.settings import IndexReactionConfig, settings
from engines.index_reaction.models import GammaRegimeSnapshot

_REFERENCE_LEVEL_SANITY_MAX_DISTANCE_PCT = 0.20


def _coerce_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_iso_datetime(value: Any, *, default: datetime) -> datetime:
    text = str(value or "").strip()
    if not text:
        return default
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return default
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _gamma_total_from_row(row: dict[str, Any]) -> float:
    return (_coerce_float(row.get("call_gamma")) or 0.0) + (
        _coerce_float(row.get("put_gamma")) or 0.0
    )


def _gamma_oi_total_from_row(row: dict[str, Any]) -> float:
    return (_coerce_float(row.get("call_gamma_oi")) or 0.0) + (
        _coerce_float(row.get("put_gamma_oi")) or 0.0
    )


def _resolve_gex_sign(greek_rows: list[dict[str, Any]], strike_rows: list[dict[str, Any]]) -> str:
    latest_total = _gamma_total_from_row(greek_rows[-1]) if greek_rows else 0.0
    if abs(latest_total) > 1e-9:
        return "positive" if latest_total > 0 else "negative"
    aggregate_oi_total = sum(_gamma_oi_total_from_row(row) for row in strike_rows)
    if abs(aggregate_oi_total) > 1e-9:
        return "positive" if aggregate_oi_total > 0 else "negative"
    return "unknown"


def _resolve_gex_magnitude(
    greek_rows: list[dict[str, Any]], strike_rows: list[dict[str, Any]]
) -> float:
    history = [
        abs(_gamma_total_from_row(row))
        for row in greek_rows[-5:]
        if abs(_gamma_total_from_row(row)) > 1e-9
    ]
    latest_total = abs(_gamma_total_from_row(greek_rows[-1])) if greek_rows else 0.0
    if latest_total > 0 and history:
        baseline = sorted(history)[len(history) // 2]
        if baseline > 0:
            return round(min(max(latest_total / baseline, 0.0), 10.0), 4)
    aggregate_oi_total = abs(sum(_gamma_oi_total_from_row(row) for row in strike_rows))
    if aggregate_oi_total > 0:
        return round(min(max(len(strike_rows) / 10.0, 1.0), 10.0), 4)
    return 0.0


def _resolve_nearest_wall(
    strike_rows: list[dict[str, Any]], *, price: float | None = None
) -> float | None:
    candidates: list[tuple[float, float]] = []
    for row in strike_rows:
        strike = _coerce_float(row.get("strike"))
        gamma_total = _gamma_oi_total_from_row(row)
        if strike is None or strike <= 0 or abs(gamma_total) <= 1e-9:
            continue
        candidates.append((strike, abs(gamma_total)))
    if not candidates:
        return None
    if price is not None and price > 0:
        candidates.sort(key=lambda item: (-item[1], abs(item[0] - price)))
    else:
        candidates.sort(key=lambda item: item[1], reverse=True)
    return round(float(candidates[0][0]), 4)


def _resolve_flip_level(
    strike_rows: list[dict[str, Any]], *, price: float | None = None
) -> float | None:
    points: list[tuple[float, float]] = []
    for row in strike_rows:
        strike = _coerce_float(row.get("strike"))
        gamma_total = _gamma_oi_total_from_row(row)
        if strike is None or strike <= 0 or abs(gamma_total) <= 1e-9:
            continue
        points.append((float(strike), float(gamma_total)))
    if len(points) < 2:
        return None
    points.sort(key=lambda item: item[0])
    sign_changes: list[tuple[float, float]] = []
    for left, right in zip(points[:-1], points[1:], strict=False):
        left_strike, left_gamma = left
        right_strike, right_gamma = right
        if left_gamma == 0:
            sign_changes.append((left_strike, 0.0))
            continue
        if right_gamma == 0:
            sign_changes.append((right_strike, 0.0))
            continue
        if left_gamma * right_gamma > 0:
            continue
        span = right_strike - left_strike
        if span <= 0:
            continue
        weight = abs(left_gamma) / (abs(left_gamma) + abs(right_gamma))
        interpolated = left_strike + (span * weight)
        distance = abs(interpolated - price) if price is not None and price > 0 else 0.0
        sign_changes.append((interpolated, distance))
    if sign_changes:
        sign_changes.sort(key=lambda item: item[1])
        return round(float(sign_changes[0][0]), 4)
    nearest_wall = _resolve_nearest_wall(strike_rows, price=price)
    return round(float(nearest_wall), 4) if nearest_wall is not None else None


def _sanitize_reference_level(
    level: float | None,
    *,
    price: float | None,
    max_distance_pct: float = _REFERENCE_LEVEL_SANITY_MAX_DISTANCE_PCT,
) -> float | None:
    if level is None or level <= 0 or price is None or price <= 0:
        return level
    distance_pct = abs(price - level) / price
    if distance_pct > max_distance_pct:
        return None
    return level


def build_gamma_snapshot_from_uw(
    *,
    symbol: str,
    greek_rows: list[dict[str, Any]],
    strike_rows: list[dict[str, Any]],
    as_of: datetime | None = None,
) -> dict[str, Any]:
    snapshot_time = as_of or datetime.now(UTC)
    price_candidates = [
        _coerce_float(row.get("price"))
        for row in reversed(strike_rows)
        if _coerce_float(row.get("price")) is not None
    ]
    price = next((value for value in price_candidates if value and value > 0), None)
    flip_level = _resolve_flip_level(strike_rows, price=price)
    nearest_wall = _resolve_nearest_wall(strike_rows, price=price)
    flip_level = _sanitize_reference_level(flip_level, price=price)
    nearest_wall = _sanitize_reference_level(nearest_wall, price=price)
    return {
        "symbol": symbol.upper(),
        "as_of": snapshot_time.isoformat(),
        "flip_level": round(float(flip_level or 0.0), 4),
        "gex_sign": _resolve_gex_sign(greek_rows, strike_rows),
        "gex_magnitude": _resolve_gex_magnitude(greek_rows, strike_rows),
        "nearest_wall": round(float(nearest_wall), 4) if nearest_wall is not None else None,
    }


def classify_gamma_regime(
    *,
    symbol: str,
    price: float,
    flip_level: float,
    gex_sign: str,
    gex_magnitude: float = 0.0,
    nearest_wall: float | None = None,
    as_of: datetime | None = None,
    provider: str = "none",
    config: IndexReactionConfig | None = None,
) -> GammaRegimeSnapshot:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    normalized_sign = str(gex_sign or "").strip().lower()
    if normalized_sign not in {"positive", "negative"}:
        normalized_sign = "unknown"

    sane_flip_level = _sanitize_reference_level(flip_level, price=price)
    sane_nearest_wall = _sanitize_reference_level(nearest_wall, price=price)

    flip_distance_pct = (
        abs(price - sane_flip_level) / sane_flip_level
        if sane_flip_level is not None and sane_flip_level > 0 and price > 0
        else float("inf")
    )
    wall_distance_pct = None
    if sane_nearest_wall is not None and sane_nearest_wall > 0 and price > 0:
        wall_distance_pct = abs(price - sane_nearest_wall) / price

    if normalized_sign == "unknown":
        regime = "unavailable"
    elif normalized_sign == "negative":
        regime = "trend"
    elif flip_distance_pct <= cfg.gamma_near_flip_pct:
        regime = "unstable"
    elif wall_distance_pct is not None and wall_distance_pct <= cfg.gamma_near_wall_pct:
        regime = "pin"
    elif sane_flip_level is None and sane_nearest_wall is None:
        regime = "unavailable"
    else:
        regime = "range"

    confidence = 0.0
    if regime != "unavailable":
        confidence = 0.35
        if gex_magnitude > 0:
            confidence += min(gex_magnitude / 10.0, 0.25)
        if flip_distance_pct != float("inf"):
            confidence += min(flip_distance_pct / max(cfg.gamma_near_flip_pct, 1e-6), 0.20)
        if wall_distance_pct is not None:
            confidence += min(wall_distance_pct / max(cfg.gamma_near_wall_pct, 1e-6), 0.10)
        confidence = min(confidence, 1.0)

    return GammaRegimeSnapshot(
        symbol=symbol.upper(),
        as_of=snapshot_time,
        flip_level=round(float(sane_flip_level or 0.0), 4),
        price=round(float(price or 0.0), 4),
        distance_from_flip_pct=round(
            0.0 if flip_distance_pct == float("inf") else float(flip_distance_pct),
            6,
        ),
        gex_sign=normalized_sign,
        gex_magnitude=round(float(gex_magnitude or 0.0), 4),
        nearest_wall=(
            round(float(sane_nearest_wall), 4) if sane_nearest_wall is not None else None
        ),
        nearest_wall_distance_pct=(
            round(float(wall_distance_pct), 6) if wall_distance_pct is not None else None
        ),
        regime=regime,
        confidence=round(confidence, 4),
        provider=provider,
    )


class GammaProvider(Protocol):
    async def get_snapshot(
        self,
        *,
        symbol: str,
        price: float,
        as_of: datetime | None = None,
    ) -> GammaRegimeSnapshot | None: ...


@dataclass(slots=True)
class NullGammaProvider:
    config: IndexReactionConfig

    async def get_snapshot(
        self,
        *,
        symbol: str,
        price: float,
        as_of: datetime | None = None,
    ) -> GammaRegimeSnapshot | None:
        return None


@dataclass(slots=True)
class FileGammaProvider:
    config: IndexReactionConfig

    def _resolve_path(self, as_of: datetime) -> Path:
        return resolve_gamma_snapshot_path(config=self.config, as_of=as_of)

    def _extract_symbol_record(self, payload: Any, symbol: str) -> dict[str, Any] | None:
        symbol_upper = symbol.upper()
        if isinstance(payload, dict):
            snapshots = payload.get("snapshots")
            if isinstance(snapshots, dict):
                record = snapshots.get(symbol_upper) or snapshots.get(symbol_upper.lower())
                if isinstance(record, dict):
                    return record
            if symbol_upper in payload and isinstance(payload[symbol_upper], dict):
                return payload[symbol_upper]
            if payload.get("symbol", "").upper() == symbol_upper:
                return payload
        if isinstance(payload, list):
            for row in payload:
                if isinstance(row, dict) and str(row.get("symbol") or "").upper() == symbol_upper:
                    return row
        return None

    async def get_snapshot(
        self,
        *,
        symbol: str,
        price: float,
        as_of: datetime | None = None,
    ) -> GammaRegimeSnapshot | None:
        snapshot_time = as_of or datetime.now(UTC)
        path = self._resolve_path(snapshot_time)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

        record = self._extract_symbol_record(payload, symbol)
        if record is None:
            return None

        record_as_of = _parse_iso_datetime(
            record.get("as_of") or payload.get("generated_at"),
            default=snapshot_time,
        )
        nearest_wall = _coerce_float(
            record.get("nearest_wall") or record.get("wall") or record.get("call_wall")
        )
        return classify_gamma_regime(
            symbol=symbol,
            price=price,
            flip_level=float(_coerce_float(record.get("flip_level")) or 0.0),
            gex_sign=str(record.get("gex_sign") or record.get("gamma_sign") or "unknown"),
            gex_magnitude=float(_coerce_float(record.get("gex_magnitude")) or 0.0),
            nearest_wall=nearest_wall,
            as_of=record_as_of,
            provider="file",
            config=self.config,
        )


def resolve_gamma_snapshot_path(
    *,
    config: IndexReactionConfig | None = None,
    as_of: datetime | None = None,
) -> Path:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    if cfg.gamma_snapshot_path:
        return Path(cfg.gamma_snapshot_path)
    base_dir = Path(cfg.snapshot_directory)
    return base_dir / f"gamma_snapshot_{snapshot_time.strftime('%Y%m%d')}.json"


async def refresh_gamma_snapshot_from_uw(
    *,
    uw_client: Any,
    symbols: tuple[str, ...] | list[str] | None = None,
    config: IndexReactionConfig | None = None,
    as_of: datetime | None = None,
    greek_timeframe: str = "2M",
    strike_limit: int = 100,
) -> dict[str, Any]:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    target_symbols = tuple(str(symbol or "").strip().upper() for symbol in (symbols or cfg.symbols))
    target_symbols = tuple(symbol for symbol in target_symbols if symbol)
    if not target_symbols:
        raise ValueError("at least one symbol is required to refresh gamma snapshot")

    async def _fetch_symbol(symbol: str) -> tuple[str, dict[str, Any]]:
        greek_rows, strike_rows = await asyncio.gather(
            uw_client.get_greek_exposure(symbol, timeframe=greek_timeframe),
            uw_client.get_spot_exposures_by_strike(symbol, limit=strike_limit),
        )
        return symbol, build_gamma_snapshot_from_uw(
            symbol=symbol,
            greek_rows=greek_rows if isinstance(greek_rows, list) else [],
            strike_rows=strike_rows if isinstance(strike_rows, list) else [],
            as_of=snapshot_time,
        )

    results = await asyncio.gather(*(_fetch_symbol(symbol) for symbol in target_symbols))
    payload = {
        "generated_at": snapshot_time.isoformat(),
        "provider": "uw",
        "snapshots": {symbol: snapshot for symbol, snapshot in results},
    }
    path = resolve_gamma_snapshot_path(config=cfg, as_of=snapshot_time)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "path": str(path),
        "generated_at": payload["generated_at"],
        "snapshots": payload["snapshots"],
    }


def describe_gamma_snapshot_source(
    *,
    config: IndexReactionConfig | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    provider = build_gamma_provider(cfg)
    if not isinstance(provider, FileGammaProvider):
        return {
            "provider": cfg.gamma_provider,
            "path": "",
            "exists": False,
            "generated_at": "",
            "age_hours": None,
            "warn_stale": False,
            "expired": False,
        }
    path = provider._resolve_path(snapshot_time)
    if not path.exists():
        return {
            "provider": cfg.gamma_provider,
            "path": str(path),
            "exists": False,
            "generated_at": "",
            "age_hours": None,
            "warn_stale": False,
            "expired": False,
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "provider": cfg.gamma_provider,
            "path": str(path),
            "exists": True,
            "generated_at": "",
            "age_hours": None,
            "warn_stale": False,
            "expired": False,
        }
    generated_at = _parse_iso_datetime(payload.get("generated_at"), default=snapshot_time)
    age_hours = max((snapshot_time - generated_at).total_seconds() / 3600.0, 0.0)
    return {
        "provider": cfg.gamma_provider,
        "path": str(path),
        "exists": True,
        "generated_at": generated_at.isoformat(),
        "age_hours": round(age_hours, 2),
        "warn_stale": age_hours >= cfg.gamma_warn_age_hours,
        "expired": age_hours >= cfg.gamma_max_age_hours,
    }


def build_gamma_provider(config: IndexReactionConfig | None = None) -> GammaProvider:
    cfg = config or settings.index_reaction
    if cfg.gamma_provider == "file":
        return FileGammaProvider(config=cfg)
    return NullGammaProvider(config=cfg)
