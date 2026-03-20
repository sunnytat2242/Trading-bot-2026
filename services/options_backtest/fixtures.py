from __future__ import annotations

from datetime import date, datetime, timezone, timedelta

from services.options_backtest.models import BacktestPosition, BacktestQuote


def _base_position(*, contracts: int, strategy_variant: str) -> BacktestPosition:
    return BacktestPosition(
        ticker="XOM",
        option_type="call",
        strike=160.0,
        expiry=date(2026, 3, 27),
        entry_timestamp=datetime(2026, 3, 19, 15, 30, tzinfo=timezone.utc),
        entry_price=2.00,
        contracts=contracts,
        strategy_variant=strategy_variant,
    )


def _quote(ts: datetime, mid: float, dte: int) -> BacktestQuote:
    spread = max(0.02, round(mid * 0.02, 2))
    bid = round(max(0.01, mid - spread / 2), 2)
    ask = round(mid + spread / 2, 2)
    return BacktestQuote(
        timestamp=ts,
        bid=bid,
        ask=ask,
        mid=round(mid, 2),
        underlying_price=160.0 + ((mid - 2.0) * 10.0),
        dte=dte,
    )


def build_fixture(name: str, strategy_variant: str) -> tuple[BacktestPosition, list[BacktestQuote]]:
    base_ts = datetime(2026, 3, 19, 15, 35, tzinfo=timezone.utc)
    if name == "single_contract_winner":
        return _base_position(contracts=1, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.10, 10),
            _quote(base_ts + timedelta(minutes=5), 2.25, 10),
            _quote(base_ts + timedelta(minutes=10), 2.45, 10),
        ]
    if name == "single_contract_large_winner":
        return _base_position(contracts=1, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.10, 10),
            _quote(base_ts + timedelta(minutes=5), 2.40, 10),
            _quote(base_ts + timedelta(minutes=10), 2.75, 10),
        ]
    if name == "green_then_giveback":
        return _base_position(contracts=2, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.31, 10),
            _quote(base_ts + timedelta(minutes=5), 2.50, 10),
            _quote(base_ts + timedelta(minutes=10), 2.20, 10),
        ]
    if name == "layered_exit":
        return _base_position(contracts=4, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.31, 10),
            _quote(base_ts + timedelta(minutes=5), 2.72, 10),
            _quote(base_ts + timedelta(minutes=10), 3.05, 10),
        ]
    if name == "low_dte_giveback":
        return _base_position(contracts=3, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.31, 7),
            _quote(base_ts + timedelta(minutes=5), 2.50, 7),
            _quote(base_ts + timedelta(minutes=10), 2.36, 7),
        ]
    if name == "quote_gap":
        return _base_position(contracts=1, strategy_variant=strategy_variant), [
            _quote(base_ts, 2.10, 10),
        ]
    raise ValueError(f"Unknown fixture: {name}")


FIXTURE_NAMES = [
    "single_contract_winner",
    "single_contract_large_winner",
    "green_then_giveback",
    "layered_exit",
    "low_dte_giveback",
    "quote_gap",
]
