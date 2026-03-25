from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from engines.zero_dte.models import IntradayBar, MarketSnapshot, OptionChainQuote
from services.zero_dte.backtest import ZeroDTEReplayFrame

ET = ZoneInfo("US/Eastern")


def build_fixture(name: str) -> list[ZeroDTEReplayFrame]:
    fixtures = {
        "neutral_take_profit": _neutral_take_profit_fixture,
        "directional_no_trade": _directional_no_trade_fixture,
    }
    if name not in fixtures:
        raise ValueError(f"unknown zero-DTE fixture: {name}")
    return fixtures[name]()


FIXTURE_NAMES = tuple(sorted(["directional_no_trade", "neutral_take_profit"]))


def _neutral_take_profit_fixture() -> list[ZeroDTEReplayFrame]:
    expiry = date(2026, 3, 23)
    return [
        ZeroDTEReplayFrame(
            snapshot=MarketSnapshot(
                symbol="SPX",
                timestamp=datetime(2026, 3, 23, 9, 40, tzinfo=ET),
                price=5284.0,
                open=5282.0,
                high=5286.0,
                low=5280.0,
                vwap=5283.5,
                vix=16.5,
                vix1d=20.5,
            ),
            bars=[
                _bar(9, 35, 5282.5, 5283.5, 5281.8, 5283.2),
                _bar(9, 37, 5283.2, 5284.1, 5282.8, 5283.8),
                _bar(9, 39, 5283.8, 5284.3, 5283.4, 5284.0),
            ],
            chain=_chain(
                expiry,
                {
                    ("PUT", 5220): (1.0, 1.2),
                    ("PUT", 5240): (3.0, 3.2),
                    ("PUT", 5285): (20.0, 20.4),
                    ("CALL", 5285): (20.2, 20.6),
                    ("CALL", 5330): (3.0, 3.2),
                    ("CALL", 5350): (1.1, 1.3),
                },
            ),
        ),
        ZeroDTEReplayFrame(
            snapshot=MarketSnapshot(
                symbol="SPX",
                timestamp=datetime(2026, 3, 23, 10, 35, tzinfo=ET),
                price=5285.0,
                open=5282.0,
                high=5287.0,
                low=5280.0,
                vwap=5284.1,
                vix=16.3,
                vix1d=19.8,
            ),
            bars=[
                _bar(10, 29, 5284.6, 5285.2, 5284.1, 5284.9),
                _bar(10, 31, 5284.9, 5285.4, 5284.3, 5285.0),
                _bar(10, 33, 5285.0, 5285.3, 5284.6, 5285.0),
            ],
            chain=_chain(
                expiry,
                {
                    ("PUT", 5220): (0.9, 1.0),
                    ("PUT", 5240): (1.8, 2.0),
                    ("PUT", 5285): (19.0, 19.5),
                    ("CALL", 5285): (18.9, 19.4),
                    ("CALL", 5330): (1.8, 2.0),
                    ("CALL", 5350): (0.9, 1.0),
                },
            ),
        ),
    ]


def _directional_no_trade_fixture() -> list[ZeroDTEReplayFrame]:
    expiry = date(2026, 3, 23)
    return [
        ZeroDTEReplayFrame(
            snapshot=MarketSnapshot(
                symbol="SPX",
                timestamp=datetime(2026, 3, 23, 9, 42, tzinfo=ET),
                price=5302.0,
                open=5288.0,
                high=5304.0,
                low=5287.5,
                vwap=5294.0,
                vix=17.0,
                vix1d=21.5,
            ),
            bars=[
                _bar(9, 36, 5292.0, 5295.0, 5291.0, 5294.8),
                _bar(9, 38, 5294.8, 5298.0, 5294.2, 5297.2),
                _bar(9, 40, 5297.2, 5302.4, 5296.8, 5301.8),
            ],
            chain=_chain(
                expiry,
                {
                    ("PUT", 5260): (2.4, 2.6),
                    ("PUT", 5280): (5.2, 5.5),
                    ("PUT", 5300): (19.5, 19.9),
                    ("CALL", 5300): (19.9, 20.2),
                    ("CALL", 5340): (2.5, 2.7),
                    ("CALL", 5360): (1.1, 1.3),
                },
            ),
        ),
    ]


def _bar(
    hour: int, minute: int, open_: float, high: float, low: float, close: float
) -> IntradayBar:
    return IntradayBar(
        timestamp=datetime(2026, 3, 23, hour, minute, tzinfo=ET),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=1000,
        vwap=(high + low + close) / 3.0,
    )


def _chain(
    expiry: date, quotes: dict[tuple[str, float], tuple[float, float]]
) -> list[OptionChainQuote]:
    rows: list[OptionChainQuote] = []
    for (right, strike), (bid, ask) in sorted(
        quotes.items(), key=lambda item: (item[0][0], item[0][1])
    ):
        rows.append(
            OptionChainQuote(
                option_symbol=f"SPX_{expiry.isoformat()}_{right}_{strike}",
                right=right,
                strike=strike,
                expiry=expiry,
                bid=bid,
                ask=ask,
            )
        )
    return rows
