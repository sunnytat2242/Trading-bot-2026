from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import settings
from engines.options.models import INDEX_ETF_TICKERS, DirectionDecision, MarketBias
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import (
    build_index_alert_record,
    build_index_flow_record,
    index_flow_artifact_symbols,
    persist_index_flow_archive_records,
    persist_index_flow_records,
)
from services.uw_normalization import filter_latest_relevant_uw_rows
from services.uw_parsers import (
    coerce_bool as _shared_coerce_bool,
)
from services.uw_parsers import (
    coerce_float as _shared_coerce_float,
)
from services.uw_parsers import (
    extract_ticker,
    parse_timestamp,
    resolve_strike,
)
from services.uw_parsers import (
    normalize_text as _shared_normalize_text,
)
from strategy.whale_filter import WhaleFilterResult, evaluate_whale_filter, infer_opening_signal

logger = logging.getLogger(__name__)

_INDEX_ALERT_TICKERS: tuple[str, ...] = ("SPY", "QQQ", "SPX", "SPXW")
_INDEX_VOLUME_ALERT_TICKERS: tuple[str, ...] = ("SPY", "QQQ", "IWM", "DIA")
_REVERSAL_CORE_SOURCES: tuple[str, ...] = (
    "market_tide",
    "spy_tide",
    "qqq_tide",
    "spx_greek",
    "spy_greek",
    "spx_strike",
    "spy_strike",
)
_REVERSAL_OPTIONAL_SOURCES: tuple[str, ...] = ("qqq_greek",)
ET = ZoneInfo("US/Eastern")


@dataclass(slots=True)
class WhaleReversalResult:
    verdict: str
    reason: str
    confidence: float | None = None
    context: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class WhaleTradeAlert:
    ticker: str
    category: str
    score: int
    total_premium: float
    placed_at: str
    direction_hint: str
    option_type: str
    strike: float | None
    expiration: str
    side: str
    opening_signal: bool
    is_multileg: bool
    volume_oi_ratio: float
    message: str
    alert_type: str
    source_record: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WhaleIndexVolumeAlert:
    ticker: str
    session: str
    direction_hint: str
    volume_ratio: float
    recent_volume: int
    baseline_volume_per_bar: float
    price_change_pct: float
    last_price: float
    placed_at: str
    message: str
    alert_type: str


def _coerce_float(value: Any) -> float | None:
    return _shared_coerce_float(value)


def _sign_to_direction(value: float) -> str:
    if value > 0:
        return "bullish"
    if value < 0:
        return "bearish"
    return "mixed"


def _coerce_bool(value: Any) -> bool:
    coerced = _shared_coerce_bool(value)
    if coerced is not None:
        return coerced
    if _normalize_text(value) == "":
        return False
    return bool(value)


def _normalize_text(value: Any) -> str:
    return _shared_normalize_text(value)


def _parse_alert_timestamp(value: Any) -> datetime | None:
    if isinstance(value, int | float):
        timestamp = float(value)
        if timestamp > 1e12:
            timestamp /= 1000.0
        try:
            return datetime.fromtimestamp(timestamp, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return parse_timestamp(value)


def _format_et_timestamp(value: Any) -> str:
    parsed = _parse_alert_timestamp(value)
    if parsed is None:
        return "unknown"
    return parsed.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _resolve_expiration(row: dict[str, Any]) -> str:
    for key in ("expiration", "expiry", "expiration_date"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return "unknown"


def _format_strike(value: float | None) -> str:
    if value is None:
        return "unknown"
    return str(int(value)) if float(value).is_integer() else f"{value:.2f}"


def _market_session_label(session_code: Any) -> str:
    normalized = _normalize_text(session_code)
    if normalized == "pr":
        return "premarket"
    if normalized == "r":
        return "regular"
    if normalized == "po":
        return "postmarket"
    return "unknown"


class WhaleEngine:
    """Thin runtime wrapper for all optional whale-flow behavior.

    This keeps the main scan cycle from knowing where whale data comes from or
    how the post-macro filter should be evaluated. A single master switch lives
    at ``settings.whale_engine.enabled``.
    """

    def is_enabled(self) -> bool:
        return bool(settings.whale_engine.enabled)

    def should_run_filter(self) -> bool:
        return self.is_enabled() and bool(settings.whale_filter.enabled)

    def should_fetch_enrichment(self) -> bool:
        return self.should_run_filter() and bool(settings.unusual_whales.enabled)

    def should_run_reversal_confirmation(self) -> bool:
        return (
            self.is_enabled()
            and bool(settings.whale_engine.reversal_enabled)
            and bool(settings.unusual_whales.enabled)
        )

    def reversal_telemetry_enabled(self) -> bool:
        return self.is_enabled() and bool(settings.whale_engine.reversal_telemetry_enabled)

    def reversal_confidence_enabled(self) -> bool:
        return self.is_enabled() and bool(settings.whale_engine.reversal_confidence_enabled)

    def reversal_strictness_mode(self) -> str:
        normalized = str(settings.whale_engine.reversal_strictness_mode or "").strip().lower()
        if normalized in {"balanced", "strict"}:
            return normalized
        return "loose"

    def should_run_trade_alerts(self) -> bool:
        return (
            self.is_enabled()
            and bool(settings.whale_engine.alerts_enabled)
            and bool(settings.unusual_whales.enabled)
            and (
                bool(settings.whale_engine.index_alerts_enabled)
                or bool(settings.whale_engine.watchlist_alerts_enabled)
            )
        )

    def should_run_index_volume_alerts(self) -> bool:
        return (
            self.is_enabled()
            and bool(settings.whale_engine.index_volume_alerts_enabled)
            and bool(settings.unusual_whales.enabled)
        )

    def should_use_reversal_stock_volume(self) -> bool:
        return self.should_run_reversal_confirmation() and bool(
            settings.whale_engine.reversal_stock_volume_enabled
        )

    def should_apply_paper_size_boost(self) -> bool:
        return (
            self.is_enabled()
            and bool(settings.whale_engine.paper_size_boost_enabled)
            and bool(settings.is_paper)
        )

    async def fetch_enrichment(self, ticker: str) -> dict[str, Any] | None:
        if not self.should_fetch_enrichment():
            return None
        return await unusual_whales.get_whale_data(ticker)

    async def fetch_reversal_context(
        self,
        *,
        market_date: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.should_run_reversal_confirmation():
            return None

        market_tide_task = unusual_whales.get_market_tide(interval_5m=True)
        spy_tide_task = unusual_whales.get_etf_tide("SPY")
        qqq_tide_task = unusual_whales.get_etf_tide("QQQ")
        greek_timeframe = str(settings.whale_engine.reversal_greek_timeframe or "").strip() or None
        strike_limit = int(settings.whale_engine.reversal_spot_strike_limit)
        spx_greek_task = unusual_whales.get_greek_exposure("SPX", timeframe=greek_timeframe)
        spy_greek_task = unusual_whales.get_greek_exposure("SPY", timeframe=greek_timeframe)
        qqq_greek_task = unusual_whales.get_greek_exposure("QQQ", timeframe=greek_timeframe)
        spx_strike_task = unusual_whales.get_spot_exposures_by_strike("SPX", limit=strike_limit)
        spy_strike_task = unusual_whales.get_spot_exposures_by_strike("SPY", limit=strike_limit)
        if self.should_use_reversal_stock_volume():
            stock_ohlc_kwargs: dict[str, Any] = {"limit": 2500}
            if market_date:
                stock_ohlc_kwargs["date"] = market_date
            spy_stock_volume_task = unusual_whales.get_stock_ohlc(
                "SPY",
                "1m",
                **stock_ohlc_kwargs,
            )
            qqq_stock_volume_task = unusual_whales.get_stock_ohlc(
                "QQQ",
                "1m",
                **stock_ohlc_kwargs,
            )
        else:
            spy_stock_volume_task = asyncio.sleep(0, result=[])
            qqq_stock_volume_task = asyncio.sleep(0, result=[])

        (
            market_tide,
            spy_tide,
            qqq_tide,
            spx_greek,
            spy_greek,
            qqq_greek,
            spx_strike,
            spy_strike,
            spy_stock_volume,
            qqq_stock_volume,
        ) = await asyncio.gather(
            market_tide_task,
            spy_tide_task,
            qqq_tide_task,
            spx_greek_task,
            spy_greek_task,
            qqq_greek_task,
            spx_strike_task,
            spy_strike_task,
            spy_stock_volume_task,
            qqq_stock_volume_task,
            return_exceptions=True,
        )

        raw_results = {
            "market_tide": market_tide,
            "spy_tide": spy_tide,
            "qqq_tide": qqq_tide,
            "spx_greek": spx_greek,
            "spy_greek": spy_greek,
            "qqq_greek": qqq_greek,
            "spx_strike": spx_strike,
            "spy_strike": spy_strike,
            "spy_stock_volume": spy_stock_volume,
            "qqq_stock_volume": qqq_stock_volume,
        }
        context: dict[str, Any] = {
            name: value if isinstance(value, list) else [] for name, value in raw_results.items()
        }
        failed_sources = sorted(
            name for name, value in raw_results.items() if isinstance(value, Exception)
        )
        missing_core_sources = sorted(
            name
            for name in _REVERSAL_CORE_SOURCES
            if not isinstance(context.get(name), list) or not context.get(name)
        )
        missing_optional_sources = sorted(
            name
            for name in _REVERSAL_OPTIONAL_SOURCES
            if not isinstance(context.get(name), list) or not context.get(name)
        )
        context["_meta"] = {
            "requested_date": market_date or "",
            "failed_sources": failed_sources,
            "missing_core_sources": missing_core_sources,
            "missing_optional_sources": missing_optional_sources,
            "available_sources": sorted(
                name
                for name, value in context.items()
                if name != "_meta" and isinstance(value, list) and value
            ),
        }
        if not any(
            isinstance(value, list) and value for key, value in context.items() if key != "_meta"
        ):
            return None
        return context

    def _opening_signal_from_alert_row(self, row: dict[str, Any]) -> bool:
        return infer_opening_signal(row)

    def _resolve_alert_side(self, row: dict[str, Any]) -> str:
        explicit_side = _normalize_text(row.get("side"))
        if explicit_side in {"ask", "bid", "mid"}:
            return explicit_side

        ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
        bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0
        if ask_premium > bid_premium:
            return "ask"
        if bid_premium > ask_premium:
            return "bid"
        return "mid"

    def _resolve_alert_direction_hint(self, row: dict[str, Any], side: str) -> str:
        option_type = _normalize_text(row.get("type"))
        if option_type == "call":
            if side == "ask":
                return "bullish"
            if side == "bid":
                return "bearish"
        elif option_type == "put":
            if side == "ask":
                return "bearish"
            if side == "bid":
                return "bullish"
        return "mixed"

    def _resolve_alert_placed_at(self, row: dict[str, Any]) -> str:
        raw_value = next(
            (
                row.get(key)
                for key in (
                    "timestamp",
                    "occurred_at",
                    "created_at",
                    "executed_at",
                    "trade_time",
                )
                if row.get(key) not in {None, ""}
            ),
            None,
        )
        return _format_et_timestamp(raw_value)

    def _resolve_alert_placed_at_dt(self, row: dict[str, Any]) -> datetime | None:
        raw_value = next(
            (
                row.get(key)
                for key in (
                    "timestamp",
                    "occurred_at",
                    "created_at",
                    "executed_at",
                    "trade_time",
                )
                if row.get(key) not in {None, ""}
            ),
            None,
        )
        return _parse_alert_timestamp(raw_value)

    def _score_unusual_trade_alert(self, row: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        total_premium = _coerce_float(row.get("total_premium")) or 0.0
        side = self._resolve_alert_side(row)
        direction_hint = self._resolve_alert_direction_hint(row, side)
        option_type = _normalize_text(row.get("type"))
        strike = resolve_strike(row)
        expiration = _resolve_expiration(row)
        volume_oi_ratio = _coerce_float(row.get("volume_oi_ratio")) or 0.0
        opening_signal = self._opening_signal_from_alert_row(row)
        is_multileg = _coerce_bool(row.get("has_multileg"))

        premium_floor = max(float(settings.whale_engine.alert_min_total_premium), 1.0)
        premium_ratio = max(total_premium / premium_floor, 0.0)

        score = 20
        score += min(25, int(round(max(premium_ratio - 1.0, 0.0) * 10)))
        if opening_signal:
            score += 20
        if side == "ask":
            score += 15
        elif side == "mid":
            score += 5
        if volume_oi_ratio >= 2.0:
            score += 15
        elif volume_oi_ratio >= 1.2:
            score += 10
        if direction_hint != "mixed":
            score += 10
        if option_type in {"call", "put"}:
            score += 5
        if is_multileg:
            score -= 25

        details = {
            "total_premium": total_premium,
            "side": side,
            "direction_hint": direction_hint,
            "option_type": option_type or "unknown",
            "strike": strike,
            "expiration": expiration,
            "opening_signal": opening_signal,
            "is_multileg": is_multileg,
            "volume_oi_ratio": volume_oi_ratio,
        }
        return max(0, min(score, 100)), details

    def _classify_stock_volume_signal(
        self,
        rows: list[dict[str, Any]],
        *,
        recent_bars: int,
        baseline_bars: int,
        min_ratio: float,
        min_move_pct: float,
    ) -> dict[str, Any]:
        valid_rows = [
            row
            for row in rows
            if isinstance(row, dict)
            and row.get("start_time") not in {None, ""}
            and _coerce_float(row.get("volume")) is not None
        ]
        if not valid_rows:
            return {
                "direction": "mixed",
                "session": "unknown",
                "session_label": "unknown",
                "volume_ratio": 0.0,
                "recent_volume": 0,
                "baseline_volume_per_bar": 0.0,
                "price_change_pct": 0.0,
                "last_price": 0.0,
                "window_start": "unknown",
                "window_end": "unknown",
            }

        ordered_rows = sorted(valid_rows, key=lambda row: str(row.get("start_time") or ""))
        session_order: list[str] = []
        session_buckets: dict[str, list[dict[str, Any]]] = {}
        session_metadata: dict[str, dict[str, str]] = {}
        for row in ordered_rows:
            session_code = _normalize_text(row.get("market_time")) or "unknown"
            parsed_start = _parse_alert_timestamp(row.get("start_time"))
            session_date = (
                parsed_start.astimezone(ET).date().isoformat()
                if parsed_start is not None
                else "unknown"
            )
            bucket_key = f"{session_date}:{session_code}"
            session_buckets.setdefault(bucket_key, []).append(row)
            session_metadata.setdefault(
                bucket_key,
                {
                    "session": session_code,
                    "session_label": _market_session_label(session_code),
                },
            )
            if not session_order or session_order[-1] != bucket_key:
                session_order.append(bucket_key)

        latest_bucket = session_order[-1]
        latest_meta = session_metadata[latest_bucket]
        latest_session = latest_meta["session"]
        session_rows = session_buckets.get(latest_bucket, [])
        min_required_rows = recent_bars + baseline_bars
        if len(session_rows) < min_required_rows:
            for candidate_bucket in reversed(session_order[:-1]):
                candidate_rows = session_buckets.get(candidate_bucket, [])
                if len(candidate_rows) >= min_required_rows:
                    latest_bucket = candidate_bucket
                    latest_meta = session_metadata[candidate_bucket]
                    latest_session = latest_meta["session"]
                    session_rows = candidate_rows
                    break
        if len(session_rows) < recent_bars + baseline_bars:
            return {
                "direction": "mixed",
                "session": latest_session,
                "session_label": latest_meta["session_label"],
                "volume_ratio": 0.0,
                "recent_volume": 0,
                "baseline_volume_per_bar": 0.0,
                "price_change_pct": 0.0,
                "last_price": _coerce_float(session_rows[-1].get("close")) or 0.0,
                "window_start": "unknown",
                "window_end": "unknown",
            }

        recent_window = session_rows[-recent_bars:]
        baseline_window = session_rows[-(recent_bars + baseline_bars) : -recent_bars]
        baseline_volumes = [
            _coerce_float(row.get("volume")) or 0.0
            for row in baseline_window
            if (_coerce_float(row.get("volume")) or 0.0) > 0.0
        ]
        baseline_volume_per_bar = median(baseline_volumes) if baseline_volumes else 0.0
        recent_volume = int(
            round(sum((_coerce_float(row.get("volume")) or 0.0) for row in recent_window))
        )
        volume_ratio = (
            recent_volume / (baseline_volume_per_bar * len(recent_window))
            if baseline_volume_per_bar > 0.0
            else 0.0
        )

        start_price = (
            _coerce_float(recent_window[0].get("open"))
            or _coerce_float(recent_window[0].get("close"))
            or 0.0
        )
        last_price = _coerce_float(recent_window[-1].get("close")) or start_price
        price_change_pct = (
            (((last_price / start_price) - 1.0) * 100.0)
            if start_price > 0.0 and last_price > 0.0
            else 0.0
        )

        direction = "mixed"
        if volume_ratio >= min_ratio and abs(price_change_pct) >= min_move_pct:
            direction = _sign_to_direction(price_change_pct)

        return {
            "direction": direction,
            "session": latest_session,
            "session_label": latest_meta["session_label"],
            "volume_ratio": round(volume_ratio, 4),
            "recent_volume": recent_volume,
            "baseline_volume_per_bar": round(baseline_volume_per_bar, 2),
            "price_change_pct": round(price_change_pct, 4),
            "last_price": round(last_price, 4),
            "window_start": _format_et_timestamp(recent_window[0].get("start_time")),
            "window_end": _format_et_timestamp(recent_window[-1].get("end_time")),
        }

    async def collect_unusual_index_volume_alerts(
        self,
        *,
        market_date: str | None = None,
    ) -> list[WhaleIndexVolumeAlert]:
        if not self.should_run_index_volume_alerts():
            return []

        stock_ohlc_kwargs: dict[str, Any] = {"limit": 2500}
        if market_date:
            stock_ohlc_kwargs["date"] = market_date
        tasks = [
            unusual_whales.get_stock_ohlc(ticker, "1m", **stock_ohlc_kwargs)
            for ticker in _INDEX_VOLUME_ALERT_TICKERS
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        recent_bars = int(settings.whale_engine.index_volume_alert_recent_bars)
        baseline_bars = int(settings.whale_engine.index_volume_alert_baseline_bars)
        min_ratio = float(settings.whale_engine.index_volume_alert_min_ratio)
        min_move_pct = float(settings.whale_engine.index_volume_alert_min_move_pct)
        min_total_volume = int(settings.whale_engine.index_volume_alert_min_total_volume)
        alerts: list[WhaleIndexVolumeAlert] = []

        for ticker, rows in zip(_INDEX_VOLUME_ALERT_TICKERS, results, strict=True):
            if not isinstance(rows, list):
                continue
            signal = self._classify_stock_volume_signal(
                rows,
                recent_bars=recent_bars,
                baseline_bars=baseline_bars,
                min_ratio=min_ratio,
                min_move_pct=min_move_pct,
            )
            if signal["direction"] == "mixed":
                continue
            if signal["recent_volume"] < min_total_volume:
                continue

            direction_hint = str(signal["direction"])
            move_pct = float(signal["price_change_pct"])
            message = (
                f"<b>UW Index Volume</b>\n"
                f"<code>{ticker}</code> {signal['session_label']} volume alert — {direction_hint}\n"
                f"Window: {signal['window_start']} to {signal['window_end']}\n"
                f"Volume: {int(signal['recent_volume']):,} | "
                f"Baseline/min: {float(signal['baseline_volume_per_bar']):,.0f} | "
                f"Ratio: {float(signal['volume_ratio']):.2f}x\n"
                f"Move: {move_pct:+.2f}% | Last: {float(signal['last_price']):.2f}"
            )

            alerts.append(
                WhaleIndexVolumeAlert(
                    ticker=ticker,
                    session=str(signal["session"]),
                    direction_hint=direction_hint,
                    volume_ratio=float(signal["volume_ratio"]),
                    recent_volume=int(signal["recent_volume"]),
                    baseline_volume_per_bar=float(signal["baseline_volume_per_bar"]),
                    price_change_pct=move_pct,
                    last_price=float(signal["last_price"]),
                    placed_at=str(signal["window_end"]),
                    message=message,
                    alert_type=f"uw_index_volume_{ticker.lower()}",
                )
            )

        alerts.sort(key=lambda alert: (alert.volume_ratio, alert.recent_volume), reverse=True)
        return alerts

    async def collect_unusual_trade_alerts(
        self,
        *,
        watchlist_tickers: list[str] | None = None,
    ) -> list[WhaleTradeAlert]:
        if not self.should_run_trade_alerts():
            return []

        index_targets = {
            ticker for ticker in _INDEX_ALERT_TICKERS if settings.whale_engine.index_alerts_enabled
        }
        watchlist_targets = {
            str(ticker or "").strip().upper()
            for ticker in (watchlist_tickers or [])
            if settings.whale_engine.watchlist_alerts_enabled and str(ticker or "").strip()
        }
        all_targets = index_targets | watchlist_targets
        if not all_targets:
            return []

        per_ticker_limit = int(settings.whale_engine.alert_flow_limit)
        global_limit = min(200, max(per_ticker_limit, per_ticker_limit * len(all_targets)))
        min_premium = float(settings.whale_engine.alert_min_total_premium)
        max_age_minutes = float(settings.whale_engine.alert_max_age_minutes)
        max_alert_age = timedelta(minutes=max_age_minutes) if max_age_minutes > 0 else None
        now = _utc_now()
        newer_than = None
        if max_alert_age is not None:
            newer_than = (now - max_alert_age).isoformat().replace("+00:00", "Z")
        rows = await unusual_whales.get_flow_alerts(
            None,
            limit=global_limit,
            min_premium=min_premium,
            newer_than=newer_than,
        )
        alerts: list[WhaleTradeAlert] = []
        artifact_records: list[dict[str, Any]] = []
        min_score = int(settings.whale_engine.alert_min_score)
        if not isinstance(rows, list) or not rows:
            return []

        rows, _stats = filter_latest_relevant_uw_rows(
            rows,
            render_time=now,
            max_age_minutes=max_age_minutes,
        )
        grouped_rows: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            ticker = extract_ticker(row)
            if not ticker or ticker not in all_targets:
                continue
            grouped_rows.setdefault(ticker, []).append(row)

        for ticker, ticker_rows in grouped_rows.items():
            category = "index" if ticker in index_targets else "watchlist"
            if category == "index" and ticker in index_flow_artifact_symbols(
                settings.index_reaction
            ):
                artifact_records.extend(build_index_flow_record(row) for row in ticker_rows)
            representative = max(
                ticker_rows,
                key=lambda row: _coerce_float(row.get("total_premium")) or 0.0,
            )
            score, details = self._score_unusual_trade_alert(representative)
            total_premium = float(details["total_premium"])
            if total_premium < min_premium or score < min_score:
                continue

            opening_label = "yes" if details["opening_signal"] else "no"
            multileg_label = "yes" if details["is_multileg"] else "no"
            option_label = str(details["option_type"]).upper()
            strike_label = _format_strike(details["strike"])
            expiration_label = str(details["expiration"])
            direction_hint = str(details["direction_hint"])
            side = str(details["side"])
            volume_oi_ratio = float(details["volume_oi_ratio"])
            placed_at = self._resolve_alert_placed_at(representative)

            message = (
                f"<b>UW Unusual Flow</b>\n"
                f"<code>{ticker}</code> {category} alert — score {score}/100\n"
                f"Placed: {placed_at}\n"
                f"Contract: {option_label} {strike_label} exp {expiration_label}\n"
                f"Premium: ${total_premium:,.0f} | Direction: {direction_hint} | "
                f"Type: {option_label} | Side: {side}\n"
                f"Opening: {opening_label} | Multileg: {multileg_label} | "
                f"Vol/OI: {volume_oi_ratio:.2f}x"
            )

            alerts.append(
                WhaleTradeAlert(
                    ticker=ticker,
                    category=category,
                    score=score,
                    total_premium=total_premium,
                    placed_at=placed_at,
                    direction_hint=direction_hint,
                    option_type=option_label,
                    strike=details["strike"],
                    expiration=expiration_label,
                    side=side,
                    opening_signal=bool(details["opening_signal"]),
                    is_multileg=bool(details["is_multileg"]),
                    volume_oi_ratio=volume_oi_ratio,
                    message=message,
                    alert_type=f"uw_unusual_{ticker.lower()}",
                    source_record=build_index_alert_record(
                        representative,
                        score=score,
                        category=category,
                        direction_hint=direction_hint,
                        option_type=option_label,
                        side=side,
                    ),
                )
            )
        alerts.sort(key=lambda alert: (alert.score, alert.total_premium), reverse=True)
        if artifact_records:
            persist_index_flow_records(artifact_records)
            persist_index_flow_archive_records(artifact_records)
        return alerts

    async def hydrate_index_flow_artifact(self) -> int:
        if not bool(settings.unusual_whales.enabled):
            return 0

        now = _utc_now()
        newer_than = (
            (now - timedelta(hours=max(int(settings.index_reaction.snapshot_lookback_hours), 1)))
            .isoformat()
            .replace("+00:00", "Z")
        )
        rows = await unusual_whales.get_flow_alerts(
            None,
            limit=max(50, len(index_flow_artifact_symbols(settings.index_reaction)) * 25),
            min_premium=min(
                float(settings.index_reaction.min_flow_premium),
                float(settings.whale_engine.alert_min_total_premium),
            ),
            newer_than=newer_than,
        )
        if not isinstance(rows, list) or not rows:
            return 0

        filtered_rows, _stats = filter_latest_relevant_uw_rows(
            rows,
            render_time=now,
            # Intentionally disable age filtering here: the bootstrap hydrate
            # already bounds rows by `newer_than` over the configured lookback.
            max_age_minutes=0.0,
        )
        index_records = [
            build_index_flow_record(row)
            for row in filtered_rows
            if extract_ticker(row) in index_flow_artifact_symbols(settings.index_reaction)
        ]
        if not index_records:
            return 0
        written = persist_index_flow_records(index_records, config=settings.index_reaction, now=now)
        persist_index_flow_archive_records(index_records, config=settings.index_reaction, now=now)
        logger.info(
            "[whale_engine] Hydrated shared index UW flow artifact with %s row(s)",
            written,
        )
        return written

    def extract_whale_data(self, enrichment: object) -> dict[str, object] | None:
        if not isinstance(enrichment, dict):
            return None
        nested = enrichment.get("whale_data")
        if isinstance(nested, dict):
            return nested

        whale_fields = (
            "ncp_net",
            "npp_zscore",
            "uwd_direction",
            "flow_structure",
            "volume",
            "open_interest",
            "side",
            "is_multileg",
        )
        if any(field in enrichment for field in whale_fields):
            return {field: enrichment.get(field) for field in whale_fields}
        return None

    def evaluate_signal(
        self,
        signal: Any,
        enrichment: object,
    ) -> WhaleFilterResult:
        if bool(getattr(signal, "fingerprint", {}).get("is_reversal_trade")):
            return WhaleFilterResult(allow=True, reason="reversal_bypass", score_adjust=0)

        whale_data = self.extract_whale_data(enrichment)
        return evaluate_whale_filter(
            signal,
            whale_data,
            strong_ncp_net_threshold=settings.whale_filter.strong_ncp_net_threshold,
            prefer_native_opening_signals=settings.whale_filter.prefer_native_opening_signals,
        )

    def resolve_paper_size_boost_multiplier(
        self,
        *,
        ticker: str,
        is_reversal_trade: bool,
        whale_trade_score: int,
    ) -> float:
        if not self.should_apply_paper_size_boost():
            return 1.0
        if is_reversal_trade:
            return 1.0

        normalized_ticker = str(ticker or "").strip().upper()
        if (
            not normalized_ticker
            or normalized_ticker in INDEX_ETF_TICKERS
            or normalized_ticker == "SPX"
        ):
            return 1.0

        min_score = int(settings.whale_engine.paper_size_boost_min_score)
        if whale_trade_score < min_score:
            return 1.0

        score_span = max(1, 100 - min_score)
        score_ratio = min(max((whale_trade_score - min_score) / score_span, 0.0), 1.0)
        aggressiveness = float(settings.whale_engine.paper_size_boost_aggressiveness)
        return round(1.0 + (score_ratio * aggressiveness), 4)

    def _classify_tide_direction(self, rows: list[dict[str, Any]]) -> str:
        sample_count = int(settings.whale_engine.reversal_required_tide_samples)
        if len(rows) < sample_count:
            return "mixed"

        min_share = float(settings.whale_engine.reversal_tide_min_directional_share)
        directions: list[str] = []
        for row in rows[-sample_count:]:
            net_call = _coerce_float(row.get("net_call_premium")) or 0.0
            net_put = _coerce_float(row.get("net_put_premium")) or 0.0
            total = abs(net_call) + abs(net_put)
            net_premium = net_call + net_put
            if total <= 1e-9:
                directions.append("mixed")
                continue
            directional_share = abs(net_premium) / total
            if directional_share < min_share or abs(net_premium) <= 1e-9:
                directions.append("mixed")
                continue
            directions.append(_sign_to_direction(net_premium))

        if not directions:
            return "mixed"
        # Consensus rule: all non-mixed bars must agree. Mixed bars are noise, not contradiction.
        # This avoids the brittle "first-bar anchor" pattern where a leading mixed bar
        # from a balanced early session silences a strong directional signal later in the window.
        non_mixed = [d for d in directions if d != "mixed"]
        if not non_mixed:
            return "mixed"
        if len(set(non_mixed)) == 1:
            return non_mixed[0]
        return "mixed"

    def _classify_greek_exposure_direction(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        if not rows:
            return {"gamma": "mixed", "charm": "mixed"}

        latest = rows[-1]
        gamma_value = (_coerce_float(latest.get("call_gamma")) or 0.0) + (
            _coerce_float(latest.get("put_gamma")) or 0.0
        )
        charm_value = (_coerce_float(latest.get("call_charm")) or 0.0) + (
            _coerce_float(latest.get("put_charm")) or 0.0
        )

        gamma_history = [
            abs(
                (_coerce_float(row.get("call_gamma")) or 0.0)
                + (_coerce_float(row.get("put_gamma")) or 0.0)
            )
            for row in rows[-5:]
        ]
        charm_history = [
            abs(
                (_coerce_float(row.get("call_charm")) or 0.0)
                + (_coerce_float(row.get("put_charm")) or 0.0)
            )
            for row in rows[-5:]
        ]
        significance_ratio = float(settings.whale_engine.reversal_exposure_significance_ratio)
        gamma_threshold = (
            (median([value for value in gamma_history if value > 1e-9]) * significance_ratio)
            if any(value > 1e-9 for value in gamma_history)
            else 0.0
        )
        charm_threshold = (
            (median([value for value in charm_history if value > 1e-9]) * significance_ratio)
            if any(value > 1e-9 for value in charm_history)
            else 0.0
        )

        gamma_direction = "mixed"
        if abs(gamma_value) >= gamma_threshold and abs(gamma_value) > 1e-9:
            gamma_direction = _sign_to_direction(gamma_value)

        charm_direction = "mixed"
        if abs(charm_value) >= charm_threshold and abs(charm_value) > 1e-9:
            charm_direction = _sign_to_direction(charm_value)

        return {
            "gamma": gamma_direction,
            "charm": charm_direction,
        }

    def _reversal_confidence(
        self,
        *,
        supportive_category_hits: int,
        contradictory_category_hits: int,
    ) -> float | None:
        if not self.reversal_confidence_enabled():
            return None
        dominant_hits = max(supportive_category_hits, contradictory_category_hits)
        return round(min(dominant_hits / 3.0, 1.0), 4)

    def _classify_spot_wall_direction(
        self,
        rows: list[dict[str, Any]],
        *,
        underlying_price: float | None = None,
    ) -> dict[str, str]:
        if not rows:
            return {"gamma": "mixed", "charm": "mixed"}

        nearest_rows = rows
        # Use the explicitly-passed underlying price for proximity filtering.
        # The old code tried rows[-1].get("price") which is not a field on
        # strike-by-strike rows — it never activated the filter.
        # When underlying_price is None, fall back to using all rows (safe default).
        if underlying_price is not None and underlying_price > 0:
            distance_pct = float(settings.whale_engine.reversal_spot_wall_distance_pct)
            filtered_rows: list[dict[str, Any]] = []
            for row in rows:
                strike_value = _coerce_float(
                    row.get("strike") or row.get("strike_price") or row.get("exercise_price")
                )
                if strike_value is None or strike_value <= 0:
                    continue
                if abs(strike_value - underlying_price) / underlying_price <= distance_pct:
                    filtered_rows.append(row)
            if filtered_rows:
                nearest_rows = filtered_rows

        gamma_value = sum(
            (_coerce_float(row.get("call_gamma_oi")) or 0.0)
            + (_coerce_float(row.get("put_gamma_oi")) or 0.0)
            for row in nearest_rows
        )
        charm_value = sum(
            (_coerce_float(row.get("call_charm_oi")) or 0.0)
            + (_coerce_float(row.get("put_charm_oi")) or 0.0)
            for row in nearest_rows
        )

        gamma_direction = _sign_to_direction(gamma_value) if abs(gamma_value) > 1e-9 else "mixed"
        charm_direction = _sign_to_direction(charm_value) if abs(charm_value) > 1e-9 else "mixed"

        return {
            "gamma": gamma_direction,
            "charm": charm_direction,
        }

    def evaluate_reversal(
        self,
        decision: DirectionDecision | None,
        context: dict[str, Any] | None,
    ) -> WhaleReversalResult:
        if decision is None or not decision.is_reversal:
            return WhaleReversalResult(verdict="neutral", reason="not_reversal")
        if not context:
            return WhaleReversalResult(verdict="neutral", reason="no_reversal_whale_data")

        strictness_mode = str(settings.whale_engine.reversal_strictness_mode or "").strip().lower()
        if strictness_mode not in {"loose", "balanced", "strict"}:
            strictness_mode = self.reversal_strictness_mode()

        meta = context.get("_meta", {}) if isinstance(context, dict) else {}
        failed_sources = list(meta.get("failed_sources", [])) if isinstance(meta, dict) else []
        missing_core_sources = (
            list(meta.get("missing_core_sources", [])) if isinstance(meta, dict) else []
        )
        missing_optional_sources = (
            list(meta.get("missing_optional_sources", [])) if isinstance(meta, dict) else []
        )
        if missing_optional_sources:
            logger.info(
                "Reversal context: optional sources absent (non-blocking): %s",
                missing_optional_sources,
            )
        if failed_sources or missing_core_sources:
            return WhaleReversalResult(
                verdict="neutral",
                reason="incomplete_reversal_whale_data",
                context={
                    "strictness_mode": strictness_mode,
                    "failed_sources": failed_sources,
                    "missing_core_sources": missing_core_sources,
                },
            )

        desired_direction = "bullish" if decision.bias == MarketBias.BULLISH else "bearish"
        opposite_direction = "bearish" if desired_direction == "bullish" else "bullish"

        summary = {
            "market_tide": self._classify_tide_direction(context.get("market_tide", [])),
            "spy_tide": self._classify_tide_direction(context.get("spy_tide", [])),
            "qqq_tide": self._classify_tide_direction(context.get("qqq_tide", [])),
            "spx_greek": self._classify_greek_exposure_direction(context.get("spx_greek", [])),
            "spy_greek": self._classify_greek_exposure_direction(context.get("spy_greek", [])),
            "qqq_greek": self._classify_greek_exposure_direction(context.get("qqq_greek", [])),
            # TODO: pass live SPX/SPY underlying price once available in reversal context
            "spx_wall": self._classify_spot_wall_direction(
                context.get("spx_strike", []), underlying_price=None
            ),
            # TODO: pass live SPX/SPY underlying price once available in reversal context
            "spy_wall": self._classify_spot_wall_direction(
                context.get("spy_strike", []), underlying_price=None
            ),
            "spy_stock_volume": self._classify_stock_volume_signal(
                context.get("spy_stock_volume", []),
                recent_bars=int(settings.whale_engine.reversal_stock_volume_recent_bars),
                baseline_bars=int(settings.whale_engine.reversal_stock_volume_baseline_bars),
                min_ratio=float(settings.whale_engine.reversal_stock_volume_min_ratio),
                min_move_pct=float(settings.whale_engine.reversal_stock_volume_min_move_pct),
            ),
            "qqq_stock_volume": self._classify_stock_volume_signal(
                context.get("qqq_stock_volume", []),
                recent_bars=int(settings.whale_engine.reversal_stock_volume_recent_bars),
                baseline_bars=int(settings.whale_engine.reversal_stock_volume_baseline_bars),
                min_ratio=float(settings.whale_engine.reversal_stock_volume_min_ratio),
                min_move_pct=float(settings.whale_engine.reversal_stock_volume_min_move_pct),
            ),
        }

        tide_votes = (summary["market_tide"], summary["spy_tide"], summary["qqq_tide"])
        supportive_tides = sum(1 for vote in tide_votes if vote == desired_direction)
        contradictory_tides = sum(1 for vote in tide_votes if vote == opposite_direction)
        supportive_gamma = sum(
            1
            for vote in (
                summary["spx_greek"]["gamma"],
                summary["spy_greek"]["gamma"],
                summary["qqq_greek"]["gamma"],
                summary["spx_wall"]["gamma"],
                summary["spy_wall"]["gamma"],
            )
            if vote == desired_direction
        )
        contradictory_gamma = sum(
            1
            for vote in (
                summary["spx_greek"]["gamma"],
                summary["spy_greek"]["gamma"],
                summary["qqq_greek"]["gamma"],
                summary["spx_wall"]["gamma"],
                summary["spy_wall"]["gamma"],
            )
            if vote == opposite_direction
        )
        supportive_charm = sum(
            1
            for vote in (
                summary["spx_greek"]["charm"],
                summary["spy_greek"]["charm"],
                summary["qqq_greek"]["charm"],
                summary["spx_wall"]["charm"],
                summary["spy_wall"]["charm"],
            )
            if vote == desired_direction
        )
        contradictory_charm = sum(
            1
            for vote in (
                summary["spx_greek"]["charm"],
                summary["spy_greek"]["charm"],
                summary["qqq_greek"]["charm"],
                summary["spx_wall"]["charm"],
                summary["spy_wall"]["charm"],
            )
            if vote == opposite_direction
        )
        supportive_stock_volume = sum(
            1
            for vote in (
                summary["spy_stock_volume"]["direction"],
                summary["qqq_stock_volume"]["direction"],
            )
            if vote == desired_direction
        )
        contradictory_stock_volume = sum(
            1
            for vote in (
                summary["spy_stock_volume"]["direction"],
                summary["qqq_stock_volume"]["direction"],
            )
            if vote == opposite_direction
        )

        min_alignment_votes = int(settings.whale_engine.reversal_min_tide_alignment_votes)
        supportive_category_hits = sum(
            (
                int(supportive_tides >= min_alignment_votes),
                int(supportive_gamma >= 1),
                int(supportive_charm >= 1),
                int(self.should_use_reversal_stock_volume() and supportive_stock_volume >= 1),
            )
        )
        contradictory_category_hits = sum(
            (
                int(contradictory_tides >= min_alignment_votes),
                int(contradictory_gamma >= 1),
                int(contradictory_charm >= 1),
                int(self.should_use_reversal_stock_volume() and contradictory_stock_volume >= 1),
            )
        )
        supportive_total_votes = (
            supportive_tides + supportive_gamma + supportive_charm + supportive_stock_volume
        )
        contradictory_total_votes = (
            contradictory_tides
            + contradictory_gamma
            + contradictory_charm
            + contradictory_stock_volume
        )
        if strictness_mode == "loose":
            max_contradictory_gamma = 1
        else:
            max_contradictory_gamma = 0
        confidence = self._reversal_confidence(
            supportive_category_hits=supportive_category_hits,
            contradictory_category_hits=contradictory_category_hits,
        )

        details = {
            **summary,
            "strictness_mode": str(settings.whale_engine.reversal_strictness_mode),
            "supportive_tides": supportive_tides,
            "contradictory_tides": contradictory_tides,
            "supportive_gamma": supportive_gamma,
            "contradictory_gamma": contradictory_gamma,
            "supportive_charm": supportive_charm,
            "contradictory_charm": contradictory_charm,
            "supportive_stock_volume": supportive_stock_volume,
            "contradictory_stock_volume": contradictory_stock_volume,
            "supportive_category_hits": supportive_category_hits,
            "contradictory_category_hits": contradictory_category_hits,
            "supportive_total_votes": supportive_total_votes,
            "contradictory_total_votes": contradictory_total_votes,
            "failed_sources": failed_sources,
            "missing_core_sources": missing_core_sources,
        }
        if strictness_mode == "strict":
            should_veto = contradictory_category_hits >= 3
            should_confirm = (
                supportive_category_hits >= 3
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma <= max_contradictory_gamma
                and contradictory_charm == 0
            )
        elif strictness_mode == "balanced":
            should_veto = contradictory_category_hits >= 3
            should_confirm = (
                supportive_category_hits >= 2
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma <= max_contradictory_gamma
            )
        else:
            should_veto = (
                contradictory_tides >= min_alignment_votes and contradictory_category_hits >= 2
            )
            should_confirm = (
                supportive_category_hits >= 2
                and contradictory_tides < min_alignment_votes
                and contradictory_gamma <= max_contradictory_gamma
            )

        if should_veto:
            return WhaleReversalResult(
                verdict="veto",
                reason="uw_reversal_contradiction",
                confidence=confidence,
                context=details,
            )

        if should_confirm:
            return WhaleReversalResult(
                verdict="confirm",
                reason="uw_reversal_confirmation",
                confidence=confidence,
                context=details,
            )

        return WhaleReversalResult(
            verdict="neutral",
            reason="uw_reversal_neutral",
            confidence=confidence,
            context=details,
        )

    async def assess_reversal(
        self,
        decision: DirectionDecision | None,
        *,
        market_date: str | None = None,
    ) -> WhaleReversalResult:
        if not self.should_run_reversal_confirmation():
            return WhaleReversalResult(verdict="neutral", reason="whale_reversal_disabled")
        context = await self.fetch_reversal_context(market_date=market_date)
        return self.evaluate_reversal(decision, context)

    def neutralize_reversal_decision(
        self,
        decision: DirectionDecision | None,
        *,
        reason: str,
    ) -> DirectionDecision | None:
        if decision is None:
            return None

        reasons = list(decision.reasons)
        if reason:
            reasons.append(reason)

        return DirectionDecision(
            bias=MarketBias.NEUTRAL,
            confidence=0.5,
            reasons=reasons,
            intraday_conflict=decision.intraday_conflict,
            structural_bias=decision.structural_bias,
            reversal_info=None,
            vix_level=decision.vix_level,
        )

    async def close(self) -> None:
        await unusual_whales.close()


whale_engine = WhaleEngine()
