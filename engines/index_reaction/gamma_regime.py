from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from config.settings import IndexReactionConfig, settings
from engines.index_reaction.models import GammaRegimeSnapshot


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

    flip_distance_pct = (
        abs(price - flip_level) / flip_level if flip_level > 0 and price > 0 else float("inf")
    )
    wall_distance_pct = None
    if nearest_wall is not None and nearest_wall > 0 and price > 0:
        wall_distance_pct = abs(price - nearest_wall) / price

    if flip_level <= 0 or normalized_sign == "unknown":
        regime = "unavailable"
    elif normalized_sign == "negative":
        regime = "trend"
    elif flip_distance_pct <= cfg.gamma_near_flip_pct:
        regime = "unstable"
    elif wall_distance_pct is not None and wall_distance_pct <= cfg.gamma_near_wall_pct:
        regime = "pin"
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
        flip_level=round(float(flip_level or 0.0), 4),
        price=round(float(price or 0.0), 4),
        distance_from_flip_pct=round(
            0.0 if flip_distance_pct == float("inf") else float(flip_distance_pct),
            6,
        ),
        gex_sign=normalized_sign,
        gex_magnitude=round(float(gex_magnitude or 0.0), 4),
        nearest_wall=round(float(nearest_wall), 4) if nearest_wall is not None else None,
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
        if self.config.gamma_snapshot_path:
            return Path(self.config.gamma_snapshot_path)
        base_dir = Path(self.config.snapshot_directory)
        return base_dir / f"gamma_snapshot_{as_of.strftime('%Y%m%d')}.json"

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


def build_gamma_provider(config: IndexReactionConfig | None = None) -> GammaProvider:
    cfg = config or settings.index_reaction
    if cfg.gamma_provider == "file":
        return FileGammaProvider(config=cfg)
    return NullGammaProvider(config=cfg)
