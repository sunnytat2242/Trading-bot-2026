"""
Unusual Whales API client for optional whale-flow enrichment.

This module stays fully separate from strategy logic. It fetches and
normalizes external flow data into the fields consumed by the
post-macro whale filter:

    - ncp_net
    - npp_zscore
    - uwd_direction
    - flow_structure
    - volume
    - open_interest
    - side
    - is_multileg

If the API is disabled, missing a key, or returns incomplete data, this
client returns ``None`` so the rest of the trading pipeline is unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import defaultdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from config.settings import settings

logger = logging.getLogger(__name__)

_ONE_SIDED_DOMINANCE_MIN = 0.65
_DIRECTION_DOMINANCE_MIN = 0.60
_USAGE_TZ = ZoneInfo("America/New_York")


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "y"}:
        return True
    if normalized in {"false", "0", "no", "n", ""}:
        return False
    return bool(value)


def _extract_data_rows(payload: Any) -> list[dict[str, Any]]:
    """Handle both documented and observed Unusual Whales response envelopes."""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []

    data = payload.get("data")
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        nested = data.get("data")
        if isinstance(nested, list):
            return [row for row in nested if isinstance(row, dict)]
    return []


def _usage_bucket_for_endpoint(endpoint: str) -> str:
    if endpoint == "/option-trades/flow-alerts":
        return "option_flow_alerts"
    if endpoint == "/market/market-tide":
        return "market_tide"
    if endpoint.endswith("/etf-tide"):
        return "etf_tide"
    if endpoint.endswith("/greek-exposure"):
        return "greek_exposure"
    if endpoint.endswith("/spot-exposures/strike"):
        return "spot_exposures_by_strike"
    if endpoint.endswith("/spot-exposures"):
        return "spot_exposures"
    if endpoint.endswith("/net-prem-ticks"):
        return "stock_net_prem_ticks"
    if endpoint.startswith("/stock/") and "/ohlc/" in endpoint:
        candle_size = endpoint.rsplit("/", 1)[-1]
        return f"stock_ohlc_{candle_size}"
    return endpoint.strip("/") or "root"


def _build_cumulative_net_prem_ticks(rows: list[dict[str, Any]]) -> list[dict[str, float]]:
    cumulative: list[dict[str, float]] = []
    call_running = 0.0
    put_running = 0.0

    for row in rows:
        call_running += _coerce_float(row.get("net_call_premium")) or 0.0
        put_running += _coerce_float(row.get("net_put_premium")) or 0.0
        cumulative.append(
            {
                "net_call_premium": call_running,
                "net_put_premium": put_running,
            }
        )

    return cumulative


def _compute_abs_zscore(values: list[float]) -> float:
    if len(values) < 3:
        return 0.0

    latest = abs(values[-1])
    history = [abs(v) for v in values[:-1]]
    if len(history) < 2:
        return 0.0

    mean = sum(history) / len(history)
    variance = sum((value - mean) ** 2 for value in history) / len(history)
    stddev = math.sqrt(variance)
    if stddev <= 1e-9:
        return 0.0
    return abs((latest - mean) / stddev)


def _directional_premium_from_alert(row: dict[str, Any]) -> tuple[float, float]:
    option_type = str(row.get("type", "")).strip().lower()
    ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0

    if option_type == "call":
        return ask_premium, bid_premium
    if option_type == "put":
        return bid_premium, ask_premium
    return 0.0, 0.0


def _aggregate_directional_premium(rows: list[dict[str, Any]]) -> tuple[float, float]:
    bullish = 0.0
    bearish = 0.0

    for row in rows:
        row_bullish, row_bearish = _directional_premium_from_alert(row)
        bullish += row_bullish
        bearish += row_bearish

    return bullish, bearish


def _select_representative_alert(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    return max(rows, key=lambda row: _coerce_float(row.get("total_premium")) or 0.0)


def _resolve_alert_side(row: dict[str, Any] | None) -> str:
    if not isinstance(row, dict):
        return "mid"
    explicit_side = str(row.get("side", "")).strip().lower()
    if explicit_side in {"ask", "bid", "mid"}:
        return explicit_side
    ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0
    if ask_premium > bid_premium:
        return "ask"
    if bid_premium > ask_premium:
        return "bid"
    return "mid"


def _build_representative_cohort(
    rows: list[dict[str, Any]],
    representative_alert: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not rows or not isinstance(representative_alert, dict):
        return []

    representative_type = str(representative_alert.get("type", "")).strip().lower()
    representative_side = _resolve_alert_side(representative_alert)
    cohort: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue

        row_type = str(row.get("type", "")).strip().lower()
        if representative_type and row_type != representative_type:
            continue

        row_side = _resolve_alert_side(row)
        if representative_side != "mid" and row_side != representative_side:
            continue

        cohort.append(row)

    return cohort or [representative_alert]


def _resolve_uwd_direction(
    bullish_premium: float,
    bearish_premium: float,
    latest_nope: float | None,
) -> str:
    total = bullish_premium + bearish_premium
    if total <= 0.0:
        return "mixed"

    dominance = max(bullish_premium, bearish_premium) / total
    premium_direction = "bullish" if bullish_premium > bearish_premium else "bearish"

    if dominance < _DIRECTION_DOMINANCE_MIN:
        return "mixed"

    if latest_nope is None or abs(latest_nope) <= 1e-9:
        return premium_direction

    nope_direction = "bullish" if latest_nope > 0 else "bearish"
    if nope_direction != premium_direction:
        return "mixed"
    return premium_direction


def _resolve_flow_structure(bullish_premium: float, bearish_premium: float) -> str:
    total = bullish_premium + bearish_premium
    if total <= 0.0:
        return "two_sided"
    dominance = max(bullish_premium, bearish_premium) / total
    return "one_sided" if dominance >= _ONE_SIDED_DOMINANCE_MIN else "two_sided"


class UnusualWhalesClient:
    """Thin async client for the subset of endpoints needed by whale filtering."""

    _AUTH_FAIL_CIRCUIT_BREAKER_THRESHOLD: int = 3
    _AUTH_FAIL_COOLDOWN_SECONDS: float = 300.0

    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._last_call_time: float = 0.0
        self._min_interval: float = 60.0 / max(settings.unusual_whales.rate_limit_per_min, 1)
        self._rate_lock: asyncio.Lock = asyncio.Lock()
        self._consecutive_auth_failures: int = 0
        self._auth_circuit_open_until: float = 0.0
        self._auth_circuit_logged: bool = False
        self._usage_day_key: str = self._current_usage_day_key()
        self._usage_total_calls: int = 0
        self._usage_successful_calls: int = 0
        self._usage_failed_calls: int = 0
        self._usage_by_bucket: dict[str, int] = defaultdict(int)
        self._usage_success_by_bucket: dict[str, int] = defaultdict(int)
        self._usage_failure_by_bucket: dict[str, int] = defaultdict(int)

    def _current_usage_day_key(self, *, now_et: datetime | None = None) -> str:
        if now_et is None:
            return datetime.now(_USAGE_TZ).date().isoformat()
        if now_et.tzinfo is None:
            return now_et.replace(tzinfo=_USAGE_TZ).date().isoformat()
        return now_et.astimezone(_USAGE_TZ).date().isoformat()

    def _ensure_usage_day(self, *, now_et: datetime | None = None) -> None:
        day_key = self._current_usage_day_key(now_et=now_et)
        if day_key == self._usage_day_key:
            return
        self._usage_day_key = day_key
        self._usage_total_calls = 0
        self._usage_successful_calls = 0
        self._usage_failed_calls = 0
        self._usage_by_bucket = defaultdict(int)
        self._usage_success_by_bucket = defaultdict(int)
        self._usage_failure_by_bucket = defaultdict(int)

    def _record_usage_start(self, endpoint: str) -> None:
        self._ensure_usage_day()
        bucket = _usage_bucket_for_endpoint(endpoint)
        self._usage_total_calls += 1
        self._usage_by_bucket[bucket] += 1

    def _record_usage_result(self, endpoint: str, *, succeeded: bool) -> None:
        self._ensure_usage_day()
        bucket = _usage_bucket_for_endpoint(endpoint)
        if succeeded:
            self._usage_successful_calls += 1
            self._usage_success_by_bucket[bucket] += 1
        else:
            self._usage_failed_calls += 1
            self._usage_failure_by_bucket[bucket] += 1

    def get_usage_snapshot(self, *, now_et: datetime | None = None) -> dict[str, Any]:
        self._ensure_usage_day(now_et=now_et)
        return {
            "date": self._usage_day_key,
            "total_calls": self._usage_total_calls,
            "successful_calls": self._usage_successful_calls,
            "failed_calls": self._usage_failed_calls,
            "by_bucket": dict(sorted(self._usage_by_bucket.items())),
            "successful_by_bucket": dict(sorted(self._usage_success_by_bucket.items())),
            "failed_by_bucket": dict(sorted(self._usage_failure_by_bucket.items())),
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _rate_limited_get(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        *,
        _retry: int = 0,
    ) -> dict[str, Any] | list[Any]:
        if not settings.unusual_whales.enabled or not settings.unusual_whales.api_key:
            return {}

        if time.time() < self._auth_circuit_open_until:
            return {}

        # Serialize rate-limit check+update so concurrent gather() calls don't
        # all read the same _last_call_time before any coroutine updates it.
        async with self._rate_lock:
            elapsed = time.time() - self._last_call_time
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            self._last_call_time = time.time()

        url = f"{settings.unusual_whales.base_url}{endpoint}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {settings.unusual_whales.api_key}",
        }

        session = await self._get_session()
        self._record_usage_start(endpoint)
        logger.info("Unusual Whales request start: %s", endpoint)

        try:
            async with session.get(url, params=params or {}, headers=headers) as resp:
                if resp.status == 200:
                    self._record_usage_result(endpoint, succeeded=True)
                    self._consecutive_auth_failures = 0
                    self._auth_circuit_logged = False
                    logger.info("Unusual Whales request ok: %s", endpoint)
                    return await resp.json()
                if resp.status == 429:
                    self._record_usage_result(endpoint, succeeded=False)
                    if _retry >= 1:
                        logger.error(
                            "Unusual Whales rate limit hit twice — giving up on %s", endpoint
                        )
                        return {}
                    logger.warning("Unusual Whales rate limit hit — backing off 60s")
                    await asyncio.sleep(60)
                    return await self._rate_limited_get(endpoint, params, _retry=_retry + 1)

                self._record_usage_result(endpoint, succeeded=False)
                if resp.status == 401:
                    self._consecutive_auth_failures += 1
                    if self._consecutive_auth_failures >= self._AUTH_FAIL_CIRCUIT_BREAKER_THRESHOLD:
                        self._auth_circuit_open_until = (
                            time.time() + self._AUTH_FAIL_COOLDOWN_SECONDS
                        )
                        if not self._auth_circuit_logged:
                            logger.warning(
                                "Unusual Whales auth failed %d times — circuit breaker open for %ds. "
                                "UW is optional; trading continues without flow data.",
                                self._consecutive_auth_failures,
                                int(self._AUTH_FAIL_COOLDOWN_SECONDS),
                            )
                            self._auth_circuit_logged = True
                    else:
                        logger.warning("Unusual Whales auth error (401) on %s", endpoint)
                    return {}

                logger.error(
                    "Unusual Whales API error %s on %s: %s",
                    resp.status,
                    endpoint,
                    await resp.text(),
                )
                return {}
        except (TimeoutError, aiohttp.ClientError) as exc:
            self._record_usage_result(endpoint, succeeded=False)
            logger.error("Unusual Whales request failed for %s: %s", endpoint, exc)
            return {}

    async def get_net_prem_ticks(self, ticker: str) -> list[dict[str, Any]]:
        payload = await self._rate_limited_get(f"/stock/{ticker}/net-prem-ticks")
        return _extract_data_rows(payload)

    async def get_flow_alerts(
        self,
        ticker: str | None = None,
        *,
        limit: int = 25,
        min_premium: float | None = None,
        newer_than: str | None = None,
        older_than: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "limit": max(1, min(limit, 200)),
        }
        if ticker:
            params["ticker_symbol"] = ticker
        if min_premium is not None and min_premium > 0:
            params["min_premium"] = min_premium
        if newer_than:
            params["newer_than"] = str(newer_than)
        if older_than:
            params["older_than"] = str(older_than)

        payload = await self._rate_limited_get(
            "/option-trades/flow-alerts",
            params,
        )
        return _extract_data_rows(payload)

    async def get_market_tide(
        self,
        *,
        interval_5m: bool = True,
    ) -> list[dict[str, Any]]:
        payload = await self._rate_limited_get(
            "/market/market-tide",
            {
                "interval_5m": str(bool(interval_5m)).lower(),
            },
        )
        return _extract_data_rows(payload)

    async def get_etf_tide(self, ticker: str) -> list[dict[str, Any]]:
        payload = await self._rate_limited_get(f"/market/{ticker}/etf-tide")
        return _extract_data_rows(payload)

    async def get_greek_exposure(
        self,
        ticker: str,
        *,
        timeframe: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if timeframe:
            params["timeframe"] = timeframe
        payload = await self._rate_limited_get(
            f"/stock/{ticker}/greek-exposure",
            params or None,
        )
        return _extract_data_rows(payload)

    async def get_spot_exposures(self, ticker: str) -> list[dict[str, Any]]:
        payload = await self._rate_limited_get(f"/stock/{ticker}/spot-exposures")
        return _extract_data_rows(payload)

    async def get_spot_exposures_by_strike(
        self,
        ticker: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        payload = await self._rate_limited_get(
            f"/stock/{ticker}/spot-exposures/strike",
            {"limit": max(1, min(limit, 500))},
        )
        return _extract_data_rows(payload)

    async def get_stock_ohlc(
        self,
        ticker: str,
        candle_size: str = "1m",
        *,
        date: str | None = None,
        end_date: str | None = None,
        timeframe: str | None = None,
        limit: int = 2500,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "limit": max(1, min(limit, 2500)),
        }
        if date:
            params["date"] = date
        if end_date:
            params["end_date"] = end_date
        if timeframe:
            params["timeframe"] = timeframe

        payload = await self._rate_limited_get(
            f"/stock/{ticker}/ohlc/{candle_size}",
            params,
        )
        return _extract_data_rows(payload)

    async def get_whale_data(self, ticker: str) -> dict[str, Any] | None:
        if not settings.unusual_whales.enabled or not settings.unusual_whales.api_key:
            return None

        net_prem_task = self.get_net_prem_ticks(ticker)
        flow_alerts_task = self.get_flow_alerts(ticker)

        net_prem_rows, flow_alert_rows = await asyncio.gather(
            net_prem_task,
            flow_alerts_task,
            return_exceptions=True,
        )

        if isinstance(net_prem_rows, Exception):
            net_prem_rows = []
        if isinstance(flow_alert_rows, Exception):
            flow_alert_rows = []

        cumulative_ticks = _build_cumulative_net_prem_ticks(
            net_prem_rows if isinstance(net_prem_rows, list) else []
        )
        alert_rows = flow_alert_rows if isinstance(flow_alert_rows, list) else []

        if not cumulative_ticks or not alert_rows:
            return None

        latest_tick = cumulative_ticks[-1]
        representative_alert = _select_representative_alert(alert_rows)
        if representative_alert is None:
            return None
        cohort_rows = _build_representative_cohort(alert_rows, representative_alert)
        bullish_premium, bearish_premium = _aggregate_directional_premium(cohort_rows)

        return {
            "ncp_net": float(latest_tick.get("net_call_premium", 0.0) or 0.0),
            "npp_zscore": float(
                _compute_abs_zscore([tick.get("net_put_premium", 0.0) for tick in cumulative_ticks])
            ),
            "uwd_direction": _resolve_uwd_direction(
                bullish_premium=bullish_premium,
                bearish_premium=bearish_premium,
                latest_nope=None,
            ),
            "flow_structure": _resolve_flow_structure(
                bullish_premium=bullish_premium,
                bearish_premium=bearish_premium,
            ),
            "volume": int(_coerce_float((representative_alert or {}).get("volume")) or 0),
            "open_interest": int(
                _coerce_float((representative_alert or {}).get("open_interest")) or 0
            ),
            "side": _resolve_alert_side(representative_alert),
            "is_multileg": _coerce_bool((representative_alert or {}).get("has_multileg", False)),
            "all_opening_trades": _coerce_bool(
                (representative_alert or {}).get("all_opening_trades", False)
            ),
            "vol_greater_oi": _coerce_bool(
                (representative_alert or {}).get("vol_greater_oi", False)
            ),
            "size_greater_oi": _coerce_bool(
                (representative_alert or {}).get("size_greater_oi", False)
            ),
            "volume_oi_ratio": float(
                _coerce_float((representative_alert or {}).get("volume_oi_ratio")) or 0.0
            ),
            "total_ask_side_prem": float(
                _coerce_float((representative_alert or {}).get("total_ask_side_prem")) or 0.0
            ),
            "total_bid_side_prem": float(
                _coerce_float((representative_alert or {}).get("total_bid_side_prem")) or 0.0
            ),
            "source": "unusual_whales",
        }

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


unusual_whales = UnusualWhalesClient()
