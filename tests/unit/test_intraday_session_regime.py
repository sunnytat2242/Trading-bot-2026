from __future__ import annotations

import pytest

from config.settings import settings
from core.models import OptionType
from engine.intraday_session_regime import (
    classify_intraday_session_regime,
    resolve_intraday_session_regime_size_multiplier,
)


def _snap(
    ticker: str,
    *,
    last: float,
    day_open: float | None = None,
    prev_close: float | None = None,
    vwap: float | None = None,
) -> dict:
    return {
        "ticker": ticker,
        "last": last,
        "day_open": day_open,
        "prev_close": prev_close,
        "vwap": vwap,
    }


def test_classify_intraday_session_regime_trend_up():
    snapshot = classify_intraday_session_regime(
        snapshot_rows=[
            _snap("SPY", last=100.8, day_open=100.0, vwap=100.2),
            _snap("AAPL", last=102.0, day_open=100.0),
            _snap("MSFT", last=101.5, day_open=100.0),
            _snap("XOM", last=99.5, day_open=100.0),
        ],
        qualified_candidates=[
            {"option_type": OptionType.CALL},
            {"option_type": OptionType.CALL},
            {"option_type": OptionType.CALL},
            {"option_type": OptionType.PUT},
        ],
    )

    assert snapshot.label == "trend_up"
    assert snapshot.market_proxy == "SPY"
    assert snapshot.proxy_reference == "day_open"
    assert snapshot.breadth_balance is not None and snapshot.breadth_balance > 0
    assert snapshot.candidate_balance is not None and snapshot.candidate_balance > 0


def test_classify_intraday_session_regime_trend_down():
    snapshot = classify_intraday_session_regime(
        snapshot_rows=[
            _snap("SPY", last=99.1, day_open=100.0, vwap=99.6),
            _snap("AAPL", last=98.0, day_open=100.0),
            _snap("MSFT", last=97.5, day_open=100.0),
            _snap("XOM", last=100.5, day_open=100.0),
        ],
        qualified_candidates=[
            {"option_type": OptionType.PUT},
            {"option_type": OptionType.PUT},
            {"option_type": OptionType.PUT},
            {"option_type": OptionType.CALL},
        ],
    )

    assert snapshot.label == "trend_down"
    assert snapshot.score <= -settings.intraday_session_regime.trend_score_threshold


def test_classify_intraday_session_regime_returns_chop_when_inputs_mixed():
    snapshot = classify_intraday_session_regime(
        snapshot_rows=[
            _snap("SPY", last=100.2, day_open=100.0),
            _snap("AAPL", last=101.0, day_open=100.0),
            _snap("MSFT", last=99.0, day_open=100.0),
        ],
        qualified_candidates=[
            {"option_type": OptionType.CALL},
            {"option_type": OptionType.PUT},
        ],
    )

    assert snapshot.label == "chop"
    assert abs(snapshot.score) < settings.intraday_session_regime.trend_score_threshold


def test_chop_regime_size_multiplier_reduces_size():
    multiplier = resolve_intraday_session_regime_size_multiplier(
        regime_label="chop",
        _option_type=OptionType.CALL,
    )

    assert multiplier == pytest.approx(settings.sizing_cascade.regime_chop_mult)
    assert multiplier < 1.0


def test_trend_up_regime_keeps_call_size_neutral():
    multiplier = resolve_intraday_session_regime_size_multiplier(
        regime_label="trend_up",
        _option_type=OptionType.CALL,
    )

    assert multiplier == pytest.approx(1.0)


def test_trend_down_regime_keeps_put_size_neutral():
    multiplier = resolve_intraday_session_regime_size_multiplier(
        regime_label="trend_down",
        _option_type=OptionType.PUT,
    )

    assert multiplier == pytest.approx(1.0)
