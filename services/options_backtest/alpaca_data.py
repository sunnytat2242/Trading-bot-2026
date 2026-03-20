from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, date
import re
from typing import Any, Optional

from data.alpaca_connector import alpaca
from services.options_backtest.models import BacktestPosition, BacktestQuote


_OCC_OPTION_SYMBOL_RE = re.compile(r"^(?P<underlying>[A-Z]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d{8})$")


@dataclass(frozen=True)
class AlpacaOptionBar:
    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timestamp": self.timestamp.isoformat(),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "price_source": "alpaca_option_bar_close",
        }


class AlpacaHistoricalOptionsLoader:
    """Research-only loader for Alpaca historical option bars."""

    async def fetch_historical_bars(
        self,
        *,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Min",
        limit: int = 10000,
    ) -> list[AlpacaOptionBar]:
        if not symbols:
            return []

        client = await alpaca.data_client()
        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "timeframe": timeframe,
            "start": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "end": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "limit": limit,
        }

        bars: list[AlpacaOptionBar] = []
        page_token: Optional[str] = None

        while True:
            if page_token:
                params["page_token"] = page_token
            else:
                params.pop("page_token", None)

            response = await client.get("/v1beta1/options/bars", params=params)
            response.raise_for_status()
            payload = response.json()

            raw_bars = payload.get("bars", {})
            if isinstance(raw_bars, dict):
                for symbol, symbol_rows in raw_bars.items():
                    for row in symbol_rows:
                        bars.append(self._normalize_bar({**row, "S": symbol}))
            else:
                for row in raw_bars:
                    bars.append(self._normalize_bar(row))

            page_token = payload.get("next_page_token")
            if not page_token:
                break

        return sorted(bars, key=lambda row: (row.symbol, row.timestamp))

    @staticmethod
    def _normalize_bar(row: dict[str, Any]) -> AlpacaOptionBar:
        ts = datetime.fromisoformat(str(row["t"]).replace("Z", "+00:00"))
        return AlpacaOptionBar(
            symbol=row["S"],
            timestamp=ts,
            open=float(row.get("o", 0.0)),
            high=float(row.get("h", 0.0)),
            low=float(row.get("l", 0.0)),
            close=float(row.get("c", 0.0)),
            volume=int(row.get("v", 0)),
        )


def parse_occ_option_symbol(symbol: str) -> dict[str, Any]:
    match = _OCC_OPTION_SYMBOL_RE.match(symbol)
    if not match:
        raise ValueError(f"Invalid OCC option symbol: {symbol}")
    expiry_raw = match.group("expiry")
    expiry = date(
        2000 + int(expiry_raw[:2]),
        int(expiry_raw[2:4]),
        int(expiry_raw[4:6]),
    )
    return {
        "underlying": match.group("underlying"),
        "expiry": expiry,
        "option_type": "call" if match.group("right") == "C" else "put",
        "strike": int(match.group("strike")) / 1000.0,
    }


def bars_to_backtest_inputs(
    *,
    symbol: str,
    bars: list[AlpacaOptionBar],
    strategy_variant: str,
    contracts: int,
) -> tuple[BacktestPosition, list[BacktestQuote]]:
    if not bars:
        raise ValueError("Cannot build backtest inputs without bars")

    parsed = parse_occ_option_symbol(symbol)
    ordered_bars = sorted(bars, key=lambda row: row.timestamp)
    first_bar = ordered_bars[0]
    position = BacktestPosition(
        ticker=parsed["underlying"],
        option_type=parsed["option_type"],
        strike=parsed["strike"],
        expiry=parsed["expiry"],
        entry_timestamp=first_bar.timestamp,
        entry_price=first_bar.close,
        contracts=contracts,
        strategy_variant=strategy_variant,
    )
    quotes = [
        BacktestQuote(
            timestamp=bar.timestamp,
            bid=bar.close,
            ask=bar.close,
            mid=bar.close,
            underlying_price=0.0,
            dte=(parsed["expiry"] - bar.timestamp.date()).days,
        )
        for bar in ordered_bars
    ]
    return position, quotes
