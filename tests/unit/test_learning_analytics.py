from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from core.models import Bar, Direction, OptionQuote, OptionType, Regime, Signal, Timeframe
from services.trade_feedback.learning_analytics import (
    build_trade_excursion_rows,
    compute_trade_excursions_from_bars,
    enrich_closed_trade_excursion_rows,
    enrich_rejected_candidate_rows,
    flatten_rejected_candidate_rows,
    load_rejected_candidate_learning_summary,
    summarize_rejected_candidate_rows,
    summarize_trade_excursion_rows,
)


def _make_signal(**overrides) -> Signal:
    defaults = dict(
        instrument_id=1,
        ticker="META",
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        strike=500.0,
        expiry=date(2026, 4, 17),
        dte=20,
        ml_confidence=0.7,
        confirming_indicators=["macd", "rsi"],
        expected_return=None,
        risk_score=0.2,
        execution_cost=0.1,
        alpha_score=0.8,
        regime=Regime.TRENDING,
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "snapshot_price": 523.4,
            "gate_quote_bid": 5.0,
            "gate_quote_ask": 5.4,
            "gate_quote_mid": 5.2,
            "gate_quote_spread_pct": 0.0769,
            "gate_quote_delta": -0.42,
            "gate_quote_dte": 20,
            "gate_expected_option_gain_dollars": 78.0,
            "gate_spread_cost_dollars": 20.0,
            "gate_ev_proxy": 48.0,
            "gate_ev_proxy_ratio": 0.092,
        },
        signal_time=datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
        thesis_direction=Direction.SHORT,
    )
    defaults.update(overrides)
    return Signal(**defaults)


def _make_option_quote(**overrides) -> OptionQuote:
    defaults = dict(
        instrument_id=1,
        ticker="META",
        snapshot_time=datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
        expiry=date(2026, 4, 17),
        strike=500.0,
        option_type=OptionType.PUT,
        bid=5.0,
        ask=5.4,
        mid=5.2,
        volume=400,
        open_interest=1500,
        implied_vol=0.32,
        delta=-0.42,
        gamma=0.02,
        theta=-0.11,
        vega=0.18,
        underlying_price=523.4,
    )
    defaults.update(overrides)
    return OptionQuote(**defaults)


def _bar(ts: datetime, close: float) -> Bar:
    return Bar(
        instrument_id=1,
        ticker="TEST",
        timeframe=Timeframe.M5,
        bar_time=ts,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=100,
    )


def test_record_gate_option_preflight_snapshot_populates_learning_fingerprint():
    import engine.scan_cycle as sc

    signal = _make_signal(fingerprint={"hv_20": 0.25})
    option_quote = _make_option_quote()

    sc._record_gate_option_preflight_snapshot(
        signal,
        option_quote,
        snapshot_price=523.4,
        features={"atr_14": 12.0},
    )

    assert signal.fingerprint["gate_quote_bid"] == pytest.approx(5.0)
    assert signal.fingerprint["gate_quote_ask"] == pytest.approx(5.4)
    assert signal.fingerprint["gate_quote_delta"] == pytest.approx(-0.42)
    assert signal.fingerprint["gate_quote_dte"] == 21
    assert "gate_ev_proxy" in signal.fingerprint
    assert "gate_ev_proxy_ratio" in signal.fingerprint


def test_build_learning_signal_item_carries_gate_metrics():
    import engine.scan_cycle as sc

    signal = _make_signal()

    item = sc._build_learning_signal_item(
        signal,
        stage="signal_gate",
        reason="rr_ratio too low",
        option_quote=_make_option_quote(),
        extra={"conviction": 0},
    )

    assert item["ticker"] == "META"
    assert item["reason"] == "rr_ratio too low"
    assert item["reason_code"] == "rr_ratio"
    assert item["direction"] == "SHORT"
    assert item["gate_ev_proxy_ratio"] == pytest.approx(0.092)
    assert item["conviction"] == 0


def test_flatten_rejected_candidate_rows_collects_learning_fields():
    scan_cycles = [
        {
            "cycle_id": 11,
            "started_at": datetime(2026, 3, 27, 16, 20, tzinfo=UTC),
            "metadata": {
                "gate_blocked": [
                    {
                        "ticker": "META",
                        "stage": "signal_gate",
                        "reason": "rr_ratio too low",
                        "reason_code": "rr_ratio",
                        "direction": "SHORT",
                        "option_type": "PUT",
                        "setup_type": "impulse",
                        "snapshot_price": 523.4,
                        "gate_ev_proxy_ratio": 0.092,
                    }
                ],
                "contract_blocked": [
                    {
                        "ticker": "MSFT",
                        "stage": "contract_filter",
                        "reason": "no tradable live option contract/quote",
                        "reason_code": "contract_unavailable",
                        "direction": "SHORT",
                        "snapshot_price": 358.8,
                    }
                ],
            },
        }
    ]

    rows = flatten_rejected_candidate_rows(scan_cycles)

    assert len(rows) == 2
    assert rows[0]["cycle_id"] == 11
    assert rows[0]["ticker"] == "META"
    assert rows[0]["reason_code"] == "rr_ratio"
    assert rows[0]["gate_ev_proxy_ratio"] == pytest.approx(0.092)
    assert rows[1]["stage"] == "contract_filter"


@pytest.mark.asyncio
async def test_enrich_rejected_candidate_rows_appends_forward_returns():
    rows = [
        {
            "timestamp": "2026-03-27T16:17:00+00:00",
            "ticker": "META",
            "spot_price_actual": 100.0,
        }
    ]

    async def fake_fetch_bars(
        ticker: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 0,
    ) -> list[Bar]:
        assert ticker == "META"
        assert timeframe == "1Min"
        return [
            _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 98.0),
            _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 95.0),
            _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 93.0),
        ]

    enriched = await enrich_rejected_candidate_rows(rows, fetch_bars=fake_fetch_bars)

    assert enriched[0]["fwd_5m_return"] == pytest.approx(-0.02)
    assert enriched[0]["fwd_15m_return"] == pytest.approx(-0.05)
    assert enriched[0]["fwd_30m_return"] == pytest.approx(-0.07)


def test_summarize_rejected_candidate_rows_groups_by_stage():
    summary = summarize_rejected_candidate_rows(
        [
            {
                "stage": "signal_gate",
                "reason": "rr_ratio",
                "reason_code": "rr_ratio",
                "fwd_15m_return": "-0.02",
            },
            {
                "stage": "signal_gate",
                "reason": "rr_ratio",
                "reason_code": "rr_ratio",
                "fwd_30m_return": "-0.03",
            },
            {
                "stage": "contract_filter",
                "reason": "no quote",
                "reason_code": "contract_unavailable",
                "fwd_15m_return": "0.01",
            },
        ]
    )

    assert summary["total_rows"] == 3
    assert summary["by_stage"]["signal_gate"] == 2
    assert summary["top_reasons"]["rr_ratio"] == 2
    assert summary["top_reason_codes"]["rr_ratio"] == 2


def test_load_rejected_candidate_learning_summary_filters_recent_rows(tmp_path):
    report_path = tmp_path / "rejected_candidates_learning.csv"
    recent_ts = datetime.now(UTC)
    stale_ts = recent_ts - timedelta(days=30)
    report_path.write_text(
        "\n".join(
            [
                "timestamp,stage,reason,reason_code,fwd_15m_return,fwd_30m_return",
                f"{recent_ts.isoformat()},signal_gate,rr_ratio,rr_ratio,-0.02,-0.03",
                f"{stale_ts.isoformat()},contract_filter,no quote,contract_unavailable,0.01,0.02",
            ]
        ),
        encoding="utf-8",
    )

    summary = load_rejected_candidate_learning_summary(report_path=report_path, days=10)

    assert summary["total_rows"] == 1
    assert summary["top_reason_codes"]["rr_ratio"] == 1


def test_build_trade_excursion_rows_extracts_learning_fields():
    rows = build_trade_excursion_rows(
        [
            {
                "trade_id": 9,
                "ticker": "META",
                "entry_time": datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
                "exit_time": datetime(2026, 3, 27, 16, 47, tzinfo=UTC),
                "option_type": "PUT",
                "is_reversal_trade": False,
                "regime": "trend_down",
                "actual_pnl": 220.0,
                "stop_type_hit": "take_profit",
                "dte_at_entry": 20,
                "fingerprint": {
                    "setup_type": "impulse",
                    "bars_since_event": 0,
                    "snapshot_price": 523.4,
                },
                "entry_payload": {
                    "quote": {"spread_pct": 0.04, "delta": -0.42, "dte": 20},
                    "option_economics": {"ev_proxy_ratio": 0.12},
                    "signal_context": {"setup_type": "impulse"},
                },
                "exit_payload": {"exit_mode": "profit_harvest_exit"},
            }
        ]
    )

    assert len(rows) == 1
    assert rows[0]["setup_type"] == "impulse"
    assert rows[0]["spot_price_actual"] == pytest.approx(523.4)
    assert rows[0]["entry_ev_proxy_ratio"] == pytest.approx(0.12)


def test_compute_trade_excursions_from_bars_is_direction_aware_for_put():
    entry_time = datetime(2026, 3, 27, 16, 17, tzinfo=UTC)
    exit_time = datetime(2026, 3, 27, 16, 47, tzinfo=UTC)
    bars = [
        _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 98.0),
        _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 95.0),
        _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 97.0),
    ]

    excursions = compute_trade_excursions_from_bars(
        entry_time=entry_time,
        exit_time=exit_time,
        base_price=100.0,
        option_type="PUT",
        bars=bars,
    )

    assert excursions["trade_mfe_pct"] == pytest.approx(0.05)
    assert excursions["trade_mae_pct"] == pytest.approx(0.02)
    assert excursions["trade_exit_return_pct"] == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_enrich_closed_trade_excursion_rows_appends_excursion_metrics():
    rows = [
        {
            "ticker": "META",
            "entry_time": "2026-03-27T16:17:00+00:00",
            "exit_time": "2026-03-27T16:47:00+00:00",
            "option_type": "CALL",
            "spot_price_actual": 100.0,
            "setup_type": "impulse",
        }
    ]

    async def fake_fetch_bars(
        ticker: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 0,
    ) -> list[Bar]:
        assert ticker == "META"
        return [
            _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 101.0),
            _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 104.0),
            _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 102.0),
        ]

    enriched = await enrich_closed_trade_excursion_rows(rows, fetch_bars=fake_fetch_bars)

    assert enriched[0]["trade_mfe_pct"] == pytest.approx(0.04)
    assert enriched[0]["trade_mae_pct"] == pytest.approx(0.01)
    assert enriched[0]["trade_exit_return_pct"] == pytest.approx(0.02)


def test_summarize_trade_excursion_rows_groups_by_setup():
    summary = summarize_trade_excursion_rows(
        [
            {
                "setup_type": "impulse",
                "trade_mfe_pct": "0.05",
                "trade_mae_pct": "-0.01",
                "trade_exit_return_pct": "0.03",
            },
            {
                "setup_type": "impulse",
                "trade_mfe_pct": "0.04",
                "trade_mae_pct": "-0.02",
                "trade_exit_return_pct": "0.01",
            },
            {
                "setup_type": "reversal",
                "trade_mfe_pct": "0.02",
                "trade_mae_pct": "-0.03",
                "trade_exit_return_pct": "-0.01",
            },
        ]
    )

    assert summary["total_rows"] == 3
    assert summary["by_setup_type"]["impulse"]["count"] == 2
    assert summary["by_setup_type"]["impulse"]["trade_win_rate"] == pytest.approx(1.0)
