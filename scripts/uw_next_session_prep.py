from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import settings
from services.unusual_whales_client import unusual_whales
from services.uw_normalization import build_uw_context_record, filter_latest_relevant_uw_rows

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
UW_PREP_SNAPSHOT_DIR = PROJECT_ROOT / "data" / "research" / "uw_next_session_prep"
_UW_PREP_FETCH_TIMEOUT_SEC = 12.0
_UW_PREP_LOOKBACK_HOURS = 18
_UW_PREP_BOARD_LIMIT = 10


@dataclass(slots=True)
class UWPrepBoardEntry:
    symbol: str
    prep_date: str
    board_session: str
    uw_prep_score: int
    uw_trust_tier: str
    dominant_side: str
    premium_total: float
    ask_premium: float
    bid_premium: float
    mid_premium: float
    repeat_same_direction_count: int
    flow_recency_minutes: float | None
    session_label: str
    market_tide_alignment: str
    opening_quality_label: str
    vol_oi_quality_label: str
    regular_hours_confirmed: bool
    likely_closing_flow: bool | None
    multileg_heavy: bool
    notes: list[str]
    score_components: dict[str, float]
    usage_mode: str = "display_only"
    directional_confidence: str = "context_only"
    trade_time_et: str | None = None
    age_minutes_at_render: float | None = None
    execution_quality: str = "mixed"
    opening_confidence: str = "unclear"
    caution_flags: list[str] | None = None
    in_claimed_window: bool | None = None
    index_macro_proxy: bool = False
    possible_paired_structure: bool = False
    hedge_like: bool = False
    call_premium: float | None = None
    put_premium: float | None = None
    bullish_bearish_bias: str = "mixed"
    top_contract_count: int | None = None
    same_strike_repeat_count: int | None = None
    same_expiry_repeat_count: int | None = None
    stale_flow_flag: bool = False
    ask_side_bias_ratio: float | None = None


def build_symbol_uw_prep_entry(
    *,
    symbol: str,
    prep_date: date,
    rows: list[dict[str, Any]],
    market_tide_rows: list[dict[str, Any]] | None,
    now_et: datetime | None = None,
) -> UWPrepBoardEntry | None:
    if not rows:
        return None

    reference_now = now_et or datetime.now(ET)
    flow_rows = [row for row in rows if isinstance(row, dict)]
    if not flow_rows:
        return None
    context = build_uw_context_record(
        symbol=symbol,
        rows=flow_rows,
        market_tide_rows=market_tide_rows,
        render_time=reference_now,
    )
    if context is None:
        return None

    notes = list(context.get("reasons") or []) or ["context only"]

    return UWPrepBoardEntry(
        symbol=symbol,
        prep_date=prep_date.isoformat(),
        board_session="next_session",
        uw_prep_score=int(context.get("context_score", 0) or 0),
        uw_trust_tier=str(context.get("uw_trust_tier") or "C"),
        dominant_side=str(context.get("dominant_side") or "mid"),
        premium_total=round(float(context.get("premium_total") or 0.0), 2),
        ask_premium=round(float(context.get("ask_premium") or 0.0), 2),
        bid_premium=round(float(context.get("bid_premium") or 0.0), 2),
        mid_premium=round(float(context.get("mid_premium") or 0.0), 2),
        repeat_same_direction_count=int(context.get("repeat_same_direction_count") or 0),
        flow_recency_minutes=context.get("age_minutes_at_render"),
        session_label=str(context.get("session_label") or "unknown"),
        market_tide_alignment=str(context.get("market_tide_alignment") or "unavailable"),
        opening_quality_label=str(context.get("opening_confidence") or "unclear"),
        vol_oi_quality_label=str(context.get("vol_oi_quality_label") or "unknown"),
        regular_hours_confirmed=bool(context.get("regular_hours_confirmed")),
        likely_closing_flow=context.get("likely_closing_flow"),
        multileg_heavy=bool(context.get("multileg_heavy")),
        notes=notes,
        score_components=dict(context.get("score_components") or {}),
        usage_mode=str(context.get("usage_mode") or "display_only"),
        directional_confidence=str(context.get("directional_confidence") or "context_only"),
        trade_time_et=context.get("trade_time_et"),
        age_minutes_at_render=context.get("age_minutes_at_render"),
        execution_quality=str(context.get("execution_quality") or "mixed"),
        opening_confidence=str(context.get("opening_confidence") or "unclear"),
        caution_flags=list(context.get("caution_flags") or []),
        in_claimed_window=context.get("in_claimed_window"),
        index_macro_proxy=bool(context.get("index_macro_proxy")),
        possible_paired_structure=bool(context.get("possible_paired_structure")),
        hedge_like=bool(context.get("hedge_like")),
        call_premium=round(float(context.get("call_premium") or 0.0), 2),
        put_premium=round(float(context.get("put_premium") or 0.0), 2),
        bullish_bearish_bias=str(context.get("bullish_bearish_bias") or "mixed"),
        top_contract_count=int(context.get("top_contract_count") or 0),
        same_strike_repeat_count=int(context.get("same_strike_repeat_count") or 0),
        same_expiry_repeat_count=int(context.get("same_expiry_repeat_count") or 0),
        stale_flow_flag=bool(context.get("stale_flow_flag")),
        ask_side_bias_ratio=context.get("ask_side_bias_ratio"),
    )


def build_uw_next_session_board(
    *,
    symbols: list[str],
    prep_date: date,
    flow_rows_by_symbol: dict[str, list[dict[str, Any]]],
    market_tide_rows: list[dict[str, Any]] | None,
    now_et: datetime | None = None,
) -> list[dict[str, Any]]:
    entries: list[UWPrepBoardEntry] = []
    for symbol in sorted({str(item).strip().upper() for item in symbols if str(item).strip()}):
        entry = build_symbol_uw_prep_entry(
            symbol=symbol,
            prep_date=prep_date,
            rows=flow_rows_by_symbol.get(symbol, []),
            market_tide_rows=market_tide_rows,
            now_et=now_et,
        )
        if entry is not None:
            entries.append(entry)

    entries.sort(
        key=lambda item: (
            item.uw_prep_score,
            item.uw_trust_tier == "A",
            item.regular_hours_confirmed,
            item.premium_total,
            item.symbol,
        ),
        reverse=True,
    )
    return [asdict(entry) for entry in entries[:_UW_PREP_BOARD_LIMIT]]


def build_uw_next_session_snapshot_payload(
    *,
    prep_date: date,
    generated_at: datetime,
    board: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "prep_date": prep_date.isoformat(),
        "generated_at": generated_at.astimezone(ET).isoformat(),
        "context_only": True,
        "execution_authority": False,
        "board_count": len(board),
        "board": board,
    }


def persist_uw_next_session_snapshot(
    *,
    prep_date: date,
    payload: dict[str, Any],
    output_dir: Path | None = None,
) -> Path:
    snapshot_dir = output_dir or UW_PREP_SNAPSHOT_DIR
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    path = snapshot_dir / f"uw_next_session_prep_{prep_date.strftime('%Y%m%d')}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


async def generate_uw_next_session_prep(
    symbols: list[str],
    *,
    prep_date: date | None = None,
    now_et: datetime | None = None,
) -> dict[str, Any]:
    if not settings.uw.next_session_prep_enabled:
        return {
            "enabled": False,
            "context_only": True,
            "message": "UW next-session prep disabled",
            "board": [],
            "snapshot_path": None,
        }

    if not settings.unusual_whales.enabled or not settings.unusual_whales.api_key:
        logger.info("[UW_PREP] UW unavailable in config — skipping board generation")
        return {
            "enabled": True,
            "context_only": True,
            "message": "UW unavailable",
            "board": [],
            "snapshot_path": None,
        }

    reference_now = now_et or datetime.now(ET)
    prep_day = prep_date or reference_now.date()
    newer_than = (
        (reference_now.astimezone(UTC) - timedelta(hours=_UW_PREP_LOOKBACK_HOURS))
        .isoformat()
        .replace(
            "+00:00",
            "Z",
        )
    )
    try:
        flow_rows_raw, market_tide_raw = await asyncio.wait_for(
            asyncio.gather(
                unusual_whales.get_flow_alerts(
                    None,
                    limit=max(50, min(200, max(len(symbols), 1) * 4)),
                    min_premium=float(settings.uw.flow_min_premium),
                    newer_than=newer_than,
                ),
                unusual_whales.get_market_tide(interval_5m=True),
                return_exceptions=True,
            ),
            timeout=_UW_PREP_FETCH_TIMEOUT_SEC,
        )
    except TimeoutError:
        logger.warning("[UW_PREP] Timed out fetching UW prep context")
        return {
            "enabled": True,
            "context_only": True,
            "message": "UW prep timed out",
            "board": [],
            "snapshot_path": None,
        }
    except Exception as exc:
        logger.warning("[UW_PREP] Failed fetching UW prep context: %s", exc)
        return {
            "enabled": True,
            "context_only": True,
            "message": "UW prep unavailable",
            "board": [],
            "snapshot_path": None,
        }

    if isinstance(flow_rows_raw, Exception):
        logger.warning("[UW_PREP] Flow alert fetch failed: %s", flow_rows_raw)
        return {
            "enabled": True,
            "context_only": True,
            "message": "UW prep unavailable",
            "board": [],
            "snapshot_path": None,
        }

    flow_rows = flow_rows_raw if isinstance(flow_rows_raw, list) else []
    market_tide_rows = market_tide_raw if isinstance(market_tide_raw, list) else []
    if isinstance(market_tide_raw, Exception):
        logger.warning("[UW_PREP] Market tide fetch failed: %s", market_tide_raw)
    flow_rows, _stats = filter_latest_relevant_uw_rows(
        flow_rows,
        render_time=reference_now,
        max_age_minutes=float(settings.whale_engine.alert_max_age_minutes or 0.0),
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    symbol_set = {str(item).strip().upper() for item in symbols if str(item).strip()}
    for row in flow_rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("ticker") or row.get("ticker_symbol") or "").strip().upper()
        if not symbol or symbol not in symbol_set:
            continue
        grouped.setdefault(symbol, []).append(row)

    board = build_uw_next_session_board(
        symbols=sorted(symbol_set),
        prep_date=prep_day,
        flow_rows_by_symbol=grouped,
        market_tide_rows=market_tide_rows,
        now_et=reference_now,
    )
    if not board:
        logger.info("[UW_PREP] No actionable context for %s symbols", len(symbol_set))
        return {
            "enabled": True,
            "context_only": True,
            "message": "No actionable UW context",
            "board": [],
            "snapshot_path": None,
        }

    snapshot_path: Path | None = None
    if settings.uw.next_session_snapshot_enabled:
        payload = build_uw_next_session_snapshot_payload(
            prep_date=prep_day,
            generated_at=reference_now,
            board=board,
        )
        try:
            snapshot_path = persist_uw_next_session_snapshot(
                prep_date=prep_day,
                payload=payload,
            )
            logger.info("[UW_PREP] Snapshot persisted to %s", snapshot_path)
        except Exception as exc:
            logger.warning("[UW_PREP] Snapshot persistence failed: %s", exc)

    logger.info("[UW_PREP] Generated %s board entries", len(board))
    return {
        "enabled": True,
        "context_only": True,
        "message": "ok",
        "board": board,
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
    }
