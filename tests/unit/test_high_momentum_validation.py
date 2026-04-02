from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from data.brokers.base import BrokerBar, OptionContract
from learning.high_momentum_validation import (
    ValidationBuilder,
    ValidationRow,
    ValidationSpec,
    _compute_path_metrics,
    build_validation_specs,
    infer_high_momentum_mode,
    summarize_validation_rows,
)
from learning.near_miss_lane_research import load_rows
from services.options_backtest.alpaca_data import AlpacaOptionBar


def test_infer_high_momentum_mode_detects_same_bar_extreme_flow() -> None:
    mode = infer_high_momentum_mode(
        side="PUT",
        reason_family="first_bar_breakdown_lacks_confirmation",
        rv_actual=50.0,
        break_distance_actual=0.01,
        intraday_chg_actual=0.0,
    )
    assert mode == "same_bar_extreme_flow"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {
                "side": "CALL",
                "reason_family": "late_after_breakout",
                "rv_actual": 9.0,
                "break_distance_actual": 0.025,
                "intraday_chg_actual": 0.002,
            },
            "live_break",
        ),
        (
            {
                "side": "PUT",
                "reason_family": "late_after_breakdown",
                "rv_actual": 30.0,
                "break_distance_actual": -0.01,
                "intraday_chg_actual": -0.001,
            },
            "recent_impulse_memory",
        ),
        (
            {
                "side": "CALL",
                "reason_family": "late_after_breakout",
                "rv_actual": 2.0,
                "break_distance_actual": 0.005,
                "intraday_chg_actual": 0.004,
            },
            "unclassified_hm",
        ),
    ],
)
def test_infer_high_momentum_mode_covers_all_non_same_bar_modes(
    kwargs: dict[str, float | str],
    expected: str,
) -> None:
    assert infer_high_momentum_mode(**kwargs) == expected


def test_compute_path_metrics_tracks_mfe_and_mae_for_puts() -> None:
    entry_time = datetime(2026, 4, 1, 14, 0, tzinfo=UTC)
    bars = [
        BrokerBar(
            symbol="SOXS",
            timestamp=entry_time,
            open=10.0,
            high=10.1,
            low=9.8,
            close=9.9,
            volume=1000,
        ),
        BrokerBar(
            symbol="SOXS",
            timestamp=entry_time.replace(minute=1),
            open=9.9,
            high=10.2,
            low=9.5,
            close=9.6,
            volume=1000,
        ),
    ]

    metrics = _compute_path_metrics(
        side="PUT",
        entry_price=10.0,
        entry_time=entry_time,
        bars=bars,
        minutes=15,
    )

    assert metrics["close_return"] == pytest.approx(0.04)
    assert metrics["mfe"] == pytest.approx(0.05)
    assert metrics["mae"] == pytest.approx(-0.02)
    assert metrics["minutes_to_mfe"] == 1.0


def test_build_validation_specs_filters_to_hm_lane() -> None:
    rows = [
        {
            "timestamp": "2026-04-01T10:01:00-04:00",
            "symbol": "SOXS",
            "side": "PUT",
            "reject_stage": "freshness_gate",
            "reject_reason": "first_bar_breakdown_lacks_confirmation: SOXS PUT breakdown on bar[-1]",
            "break_gap": "0.0",
            "rv_gap": "0.0",
            "intraday_gap": "0.0",
            "break_distance_actual": "0.008",
            "intraday_chg_actual": "0.0007",
            "rv_actual": "40.0",
            "near_miss_score": "0.66",
            "spot_price_actual": "35.0",
            "flow_primary_detected": "false",
            "flow_primary_confidence": "",
            "liquid_underlying": "true",
        },
        {
            "timestamp": "2026-04-01T10:05:00-04:00",
            "symbol": "PBR",
            "side": "CALL",
            "reject_stage": "freshness_gate",
            "reject_reason": "late_after_breakout: no close at/above 20-day high within 6 bars",
            "break_gap": "0.009",
            "rv_gap": "0.0",
            "intraday_gap": "0.0",
            "break_distance_actual": "0.009",
            "intraday_chg_actual": "0.01",
            "rv_actual": "3.0",
            "near_miss_score": "0.50",
            "spot_price_actual": "14.0",
            "flow_primary_detected": "false",
            "flow_primary_confidence": "",
            "liquid_underlying": "false",
        },
    ]

    specs = build_validation_specs(rows, start_date="2026-04-01", end_date="2026-04-01")

    assert len(specs) == 1
    assert specs[0].symbol == "SOXS"
    assert specs[0].inferred_hm_mode == "same_bar_extreme_flow"


def test_build_validation_specs_from_fixture_are_stable() -> None:
    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures" / "high_momentum_replay_fixture.csv"
    )

    specs = build_validation_specs(
        load_rows(fixture_path),
        start_date="2026-04-01",
        end_date="2026-04-01",
    )

    assert [(spec.event_id, spec.inferred_hm_mode) for spec in specs] == [
        (
            "2026-04-01|SOXS|PUT|first_bar_breakdown_lacks_confirmation",
            "same_bar_extreme_flow",
        ),
        ("2026-04-01|PFE|CALL|late_after_breakout", "live_break"),
    ]
    assert specs[0].representative_timestamp == "2026-04-01T10:03:00-04:00"
    assert specs[0].representative_rv_actual == 44.0
    assert specs[1].representative_timestamp == "2026-04-01T12:24:00-04:00"
    assert specs[1].representative_break_distance_actual == pytest.approx(0.022)


def test_summarize_validation_rows_groups_by_mode() -> None:
    rows = [
        ValidationRow(
            event_id="1",
            trade_date="2026-04-01",
            symbol="SOXS",
            side="PUT",
            lane="high_momentum_continuation",
            hm_mode="same_bar_extreme_flow",
            reason_family="first_bar_breakdown_lacks_confirmation",
            observations=1,
            event_start_timestamp="2026-04-01T10:01:00-04:00",
            representative_timestamp="2026-04-01T10:01:00-04:00",
            entry_price=35.0,
            rv_actual=50.0,
            break_distance_actual=0.01,
            intraday_chg_actual=0.0,
            near_miss_score=0.66,
            flow_primary_detected=False,
            flow_primary_confidence=None,
            atr_14=1.5,
            atr_pct=0.04,
            break_distance_atr=0.23,
            session_range_so_far_pct=0.03,
            distance_to_session_high_pct=0.01,
            distance_to_session_low_pct=0.0,
            distance_to_directional_extreme_pct=0.0,
            close_return_15m=0.01,
            close_return_30m=0.02,
            mfe_15m=0.03,
            mae_15m=-0.01,
            mfe_30m=0.04,
            mae_30m=-0.015,
            minutes_to_mfe_30m=6.0,
            minutes_to_mae_30m=1.0,
            option_symbol="SOXS260515P00035000",
            option_entry_price=5.0,
            option_return_15m=0.02,
            option_return_30m=0.03,
            option_mfe_30m=0.05,
            option_mae_30m=-0.01,
            option_minutes_to_mfe_30m=4.0,
            option_minutes_to_mae_30m=2.0,
            option_bars_found=31,
            option_contract_source="alpaca_nearest_spot",
        )
    ]

    summary = summarize_validation_rows(rows)

    assert summary["events"] == 1
    assert summary["mode_counts"]["same_bar_extreme_flow"] == 1
    assert summary["mode_summaries"]["same_bar_extreme_flow"]["option_positive_rate_30m"] == 1.0


class _FakeBroker:
    def __init__(
        self,
        *,
        minute_bars: list[BrokerBar],
        daily_bars: list[BrokerBar],
        contracts: list[OptionContract],
    ) -> None:
        self.minute_bars = minute_bars
        self.daily_bars = daily_bars
        self.contracts = contracts
        self.calls: list[tuple[str, str]] = []

    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        _start: datetime,
        _end: datetime,
        *,
        limit: int,
    ) -> list[BrokerBar]:
        del limit
        self.calls.append((symbol, timeframe))
        if timeframe == "1Min":
            return self.minute_bars
        return self.daily_bars

    async def get_option_contracts(self, symbol: str, *, right: str) -> list[OptionContract]:
        self.calls.append((symbol, f"contracts:{right}"))
        return self.contracts


class _FakeOptionsLoader:
    def __init__(self, bars_by_symbol: dict[str, list[AlpacaOptionBar]]) -> None:
        self.bars_by_symbol = bars_by_symbol
        self.requests: list[list[str]] = []

    async def fetch_historical_bars(
        self,
        *,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Min",
        limit: int = 10000,
    ) -> list[AlpacaOptionBar]:
        del start, end, timeframe, limit
        self.requests.append(list(symbols))
        rows: list[AlpacaOptionBar] = []
        for symbol in symbols:
            rows.extend(self.bars_by_symbol.get(symbol, []))
        return rows


def _daily_bars_for_atr(symbol: str, base_price: float) -> list[BrokerBar]:
    start = datetime(2026, 3, 2, 20, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    for idx in range(20):
        close = base_price + idx * 0.4
        bars.append(
            BrokerBar(
                symbol=symbol,
                timestamp=start + timedelta(days=idx),
                open=close - 0.3,
                high=close + 1.0,
                low=close - 1.0,
                close=close,
                volume=1_000_000,
            )
        )
    return bars


@pytest.mark.asyncio
async def test_validation_builder_build_row_selects_first_contract_with_available_bars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import learning.high_momentum_validation as mod

    minute_bars = [
        BrokerBar(
            symbol="XYZ",
            timestamp=datetime(2026, 4, 1, 13, 58, tzinfo=UTC),
            open=99.0,
            high=99.5,
            low=98.0,
            close=99.2,
            volume=1000,
        ),
        BrokerBar(
            symbol="XYZ",
            timestamp=datetime(2026, 4, 1, 13, 59, tzinfo=UTC),
            open=99.2,
            high=100.0,
            low=98.5,
            close=99.8,
            volume=1000,
        ),
        BrokerBar(
            symbol="XYZ",
            timestamp=datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
            open=100.0,
            high=100.5,
            low=99.8,
            close=100.2,
            volume=1000,
        ),
        BrokerBar(
            symbol="XYZ",
            timestamp=datetime(2026, 4, 1, 14, 1, tzinfo=UTC),
            open=100.2,
            high=102.0,
            low=100.1,
            close=101.5,
            volume=1000,
        ),
        BrokerBar(
            symbol="XYZ",
            timestamp=datetime(2026, 4, 1, 14, 5, tzinfo=UTC),
            open=101.5,
            high=103.0,
            low=101.0,
            close=102.8,
            volume=1000,
        ),
    ]
    contracts = [
        OptionContract(
            underlying="XYZ",
            contract_id="XYZ260424C00100000",
            expiry=date(2026, 4, 24),
            strike=100.0,
            right="C",
        ),
        OptionContract(
            underlying="XYZ",
            contract_id="XYZ260424C00105000",
            expiry=date(2026, 4, 24),
            strike=105.0,
            right="C",
        ),
    ]
    option_bars = {
        "XYZ260424C00105000": [
            AlpacaOptionBar(
                symbol="XYZ260424C00105000",
                timestamp=datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
                open=2.0,
                high=2.1,
                low=1.9,
                close=2.0,
                volume=10,
            ),
            AlpacaOptionBar(
                symbol="XYZ260424C00105000",
                timestamp=datetime(2026, 4, 1, 14, 1, tzinfo=UTC),
                open=2.0,
                high=2.5,
                low=2.0,
                close=2.4,
                volume=12,
            ),
            AlpacaOptionBar(
                symbol="XYZ260424C00105000",
                timestamp=datetime(2026, 4, 1, 14, 5, tzinfo=UTC),
                open=2.4,
                high=2.7,
                low=2.3,
                close=2.6,
                volume=14,
            ),
        ]
    }

    monkeypatch.setattr(
        mod,
        "active_broker",
        _FakeBroker(
            minute_bars=minute_bars,
            daily_bars=_daily_bars_for_atr("XYZ", 95.0),
            contracts=contracts,
        ),
    )

    builder = ValidationBuilder()
    fake_loader = _FakeOptionsLoader(option_bars)
    builder._options_loader = fake_loader

    row = await builder.build_row(
        ValidationSpec(
            event_id="2026-04-01|XYZ|CALL|late_after_breakout",
            trade_date="2026-04-01",
            symbol="XYZ",
            side="CALL",
            lane="high_momentum_continuation",
            reason_family="late_after_breakout",
            observations=3,
            event_start_timestamp="2026-04-01T10:00:00-04:00",
            representative_timestamp="2026-04-01T10:00:00-04:00",
            representative_rv_actual=11.0,
            representative_break_distance_actual=0.022,
            representative_intraday_chg_actual=0.002,
            representative_spot_price=100.0,
            representative_near_miss_score=0.76,
            flow_primary_detected=False,
            flow_primary_confidence=None,
            inferred_hm_mode="live_break",
        )
    )

    assert row.close_return_30m == pytest.approx(0.028)
    assert row.mfe_30m == pytest.approx(0.03)
    assert row.mae_30m == pytest.approx(-0.002)
    assert row.distance_to_directional_extreme_pct == pytest.approx(0.005)
    assert row.atr_14 is not None
    assert row.break_distance_atr is not None
    assert row.option_symbol == "XYZ260424C00105000"
    assert row.option_contract_source == "alpaca_nearest_spot"
    assert row.option_return_30m == pytest.approx(0.30)
    assert row.option_mfe_30m == pytest.approx(0.35)
    assert row.option_mae_30m == pytest.approx(-0.05)
    assert row.option_bars_found == 3
    assert fake_loader.requests == [["XYZ260424C00100000", "XYZ260424C00105000"]]


@pytest.mark.asyncio
async def test_validation_builder_build_row_handles_missing_data_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import learning.high_momentum_validation as mod

    minute_bars = [
        BrokerBar(
            symbol="ABC",
            timestamp=datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
            open=50.0,
            high=50.5,
            low=49.5,
            close=50.1,
            volume=500,
        ),
        BrokerBar(
            symbol="ABC",
            timestamp=datetime(2026, 4, 1, 13, 59, tzinfo=UTC),
            open=50.1,
            high=50.3,
            low=49.9,
            close=50.2,
            volume=500,
        ),
    ]

    monkeypatch.setattr(
        mod,
        "active_broker",
        _FakeBroker(minute_bars=minute_bars, daily_bars=[], contracts=[]),
    )

    builder = ValidationBuilder()
    builder._options_loader = _FakeOptionsLoader({})

    row = await builder.build_row(
        ValidationSpec(
            event_id="2026-04-01|ABC|PUT|late_after_breakdown",
            trade_date="2026-04-01",
            symbol="ABC",
            side="PUT",
            lane="high_momentum_continuation",
            reason_family="late_after_breakdown",
            observations=2,
            event_start_timestamp="2026-04-01T10:00:00-04:00",
            representative_timestamp="2026-04-01T10:00:00-04:00",
            representative_rv_actual=30.0,
            representative_break_distance_actual=-0.01,
            representative_intraday_chg_actual=-0.001,
            representative_spot_price=50.0,
            representative_near_miss_score=0.7,
            flow_primary_detected=False,
            flow_primary_confidence=None,
            inferred_hm_mode="recent_impulse_memory",
        )
    )

    assert row.close_return_30m is None
    assert row.mfe_30m is None
    assert row.mae_30m is None
    assert row.atr_14 is None
    assert row.option_symbol is None
    assert row.option_entry_price is None
    assert row.option_return_30m is None
    assert row.option_bars_found == 0
    assert row.session_range_so_far_pct == pytest.approx(0.02)
    assert row.distance_to_directional_extreme_pct == pytest.approx(0.01)
