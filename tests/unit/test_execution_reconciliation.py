"""Tests for execution/reconciliation.py — pure logic functions.

All tests in this file exercise pure functions that require no DB or broker connection.
The StartupReconciliationService (DB-dependent) is covered by integration tests.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from data.brokers.base import BrokerPosition
from execution.reconciliation import (
    PositionIdentity,
    ReconciliationReport,
    broker_identity,
    build_reconciliation_report,
    db_trade_identity,
    normalize_broker_position_snapshot,
    parse_occ_option_symbol,
    signed_db_quantity,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_broker_position(
    symbol: str,
    qty: int = 1,
    avg_entry_price: float = 5.0,
    asset_class: str = "option",
) -> BrokerPosition:
    return BrokerPosition(
        symbol=symbol,
        qty=qty,
        avg_entry_price=avg_entry_price,
        market_value=qty * avg_entry_price * 100,
        unrealized_pl=0.0,
        unrealized_plpc=0.0,
        asset_class=asset_class,
    )


def _make_db_trade(
    trade_id: int,
    ticker: str,
    direction: str = "long",
    option_type: str = "call",
    contracts: int = 1,
    strike: float = 157.0,
    expiry: date | None = None,
    option_contract: str = "AAPL260327C00157000",
    entry_price: float = 5.0,
    entry_time: datetime | None = None,
    fingerprint: dict | None = None,
) -> dict:
    return {
        "trade_id": trade_id,
        "ticker": ticker,
        "direction": direction,
        "option_type": option_type,
        "option_contract": option_contract,
        "strike": strike,
        "expiry": expiry or date(2026, 3, 27),
        "contracts": contracts,
        "entry_price": entry_price,
        "entry_time": entry_time or datetime(2026, 3, 27, 9, 30, 0, tzinfo=UTC),
        "fingerprint": fingerprint or {},
    }


# ---------------------------------------------------------------------------
# parse_occ_option_symbol
# ---------------------------------------------------------------------------


class TestParseOccOptionSymbol:
    def test_call_option_parses_correctly(self):
        result = parse_occ_option_symbol("AAPL260327C00157000")
        assert result is not None
        assert result.asset_class == "option"
        assert result.ticker == "AAPL"
        assert result.expiry == date(2026, 3, 27)
        assert result.strike == pytest.approx(157.0)
        assert result.option_side == "C"

    def test_put_option_parses_correctly(self):
        result = parse_occ_option_symbol("SPY260417P00550000")
        assert result is not None
        assert result.ticker == "SPY"
        assert result.option_side == "P"
        assert result.strike == pytest.approx(550.0)
        assert result.expiry == date(2026, 4, 17)

    def test_fractional_strike_parsed_correctly(self):
        # strike field is 8 digits / 1000: 00157500 → 157.5
        result = parse_occ_option_symbol("XOM260327C00157500")
        assert result is not None
        assert result.strike == pytest.approx(157.5)

    def test_multi_char_ticker(self):
        result = parse_occ_option_symbol("NVDA260620C00900000")
        assert result is not None
        assert result.ticker == "NVDA"

    def test_invalid_symbol_returns_none(self):
        assert parse_occ_option_symbol("AAPL") is None
        assert parse_occ_option_symbol("") is None
        assert parse_occ_option_symbol("not-an-occ-symbol") is None

    def test_invalid_date_returns_none(self):
        # month 13 is invalid
        assert parse_occ_option_symbol("AAPL261327C00157000") is None


# ---------------------------------------------------------------------------
# broker_identity
# ---------------------------------------------------------------------------


class TestBrokerIdentity:
    def test_option_symbol_returns_position_identity(self):
        pos = _make_broker_position("AAPL260327C00157000", asset_class="option")
        result = broker_identity(pos)
        assert result is not None
        assert result.asset_class == "option"
        assert result.ticker == "AAPL"

    def test_equity_symbol_returns_equity_identity(self):
        pos = _make_broker_position("AAPL", asset_class="us_equity")
        result = broker_identity(pos)
        assert result is not None
        assert result.asset_class == "us_equity"
        assert result.ticker == "AAPL"

    def test_unrecognized_option_symbol_returns_none(self):
        pos = _make_broker_position("NOTANOCC", asset_class="option")
        result = broker_identity(pos)
        assert result is None

    def test_us_option_asset_class_also_parsed(self):
        pos = _make_broker_position("SPY260417P00550000", asset_class="us_option")
        result = broker_identity(pos)
        assert result is not None
        assert result.ticker == "SPY"


# ---------------------------------------------------------------------------
# PositionIdentity.as_key and label
# ---------------------------------------------------------------------------


class TestPositionIdentity:
    def test_option_key_includes_all_fields(self):
        identity = PositionIdentity(
            asset_class="option",
            ticker="AAPL",
            expiry=date(2026, 3, 27),
            strike=157.0,
            option_side="C",
        )
        key = identity.as_key()
        assert key == ("option", "AAPL", "2026-03-27", 157.0, "C")

    def test_equity_key_has_none_fields(self):
        identity = PositionIdentity(asset_class="us_equity", ticker="AAPL")
        key = identity.as_key()
        assert key == ("us_equity", "AAPL", None, None, None)

    def test_strike_rounded_to_three_decimals_in_key(self):
        identity = PositionIdentity(
            asset_class="option",
            ticker="X",
            expiry=date(2026, 1, 1),
            strike=157.5001,
            option_side="C",
        )
        assert identity.as_key()[3] == pytest.approx(157.5)

    def test_option_label_includes_all_parts(self):
        identity = PositionIdentity(
            asset_class="option",
            ticker="AAPL",
            expiry=date(2026, 3, 27),
            strike=157.0,
            option_side="C",
        )
        label = identity.label()
        assert "AAPL" in label
        assert "2026-03-27" in label
        assert "157" in label
        assert "C" in label

    def test_equity_label_is_just_ticker(self):
        identity = PositionIdentity(asset_class="us_equity", ticker="MSFT")
        assert identity.label() == "MSFT"


# ---------------------------------------------------------------------------
# db_trade_identity
# ---------------------------------------------------------------------------


class TestDbTradeIdentity:
    def test_call_option_trade(self):
        row = _make_db_trade(1, "AAPL", option_type="call", strike=157.0, expiry=date(2026, 3, 27))
        identity = db_trade_identity(row)
        assert identity.asset_class == "option"
        assert identity.ticker == "AAPL"
        assert identity.option_side == "C"
        assert identity.strike == pytest.approx(157.0)

    def test_put_option_trade(self):
        row = _make_db_trade(2, "SPY", option_type="put", strike=550.0)
        identity = db_trade_identity(row)
        assert identity.option_side == "P"

    def test_stock_trade_returns_equity(self):
        row = _make_db_trade(
            3,
            "AAPL",
            option_type="stk",
            expiry=None,
            strike=0.0,
            option_contract="STOCK:AAPL:BROKER_RECON",
        )
        row["expiry"] = None
        identity = db_trade_identity(row)
        assert identity.asset_class == "us_equity"
        assert identity.option_side is None

    def test_key_matches_broker_identity_for_same_position(self):
        broker_pos = _make_broker_position("AAPL260327C00157000", asset_class="option")
        db_row = _make_db_trade(
            1, "AAPL", option_type="call", strike=157.0, expiry=date(2026, 3, 27)
        )
        broker_key = broker_identity(broker_pos).as_key()
        db_key = db_trade_identity(db_row).as_key()
        assert broker_key == db_key


# ---------------------------------------------------------------------------
# signed_db_quantity
# ---------------------------------------------------------------------------


class TestSignedDbQuantity:
    def test_long_position_is_positive(self):
        row = _make_db_trade(1, "AAPL", direction="long", contracts=3)
        assert signed_db_quantity(row) == 3

    def test_short_position_is_negative(self):
        row = _make_db_trade(1, "AAPL", direction="short", contracts=2)
        assert signed_db_quantity(row) == -2

    def test_sign_determined_by_direction_not_contracts_sign(self):
        # contracts is always stored as positive in DB
        row = _make_db_trade(1, "AAPL", direction="short", contracts=5)
        assert signed_db_quantity(row) < 0


# ---------------------------------------------------------------------------
# build_reconciliation_report — core reconciliation logic
# ---------------------------------------------------------------------------


class TestBuildReconciliationReport:
    def test_empty_inputs_produce_empty_report(self):
        report = build_reconciliation_report([], [])
        assert report.broker_position_count == 0
        assert report.db_open_trade_count == 0
        assert report.matched_count == 0
        assert report.items == []

    def test_matched_position_counted_correctly(self):
        broker_pos = _make_broker_position("AAPL260327C00157000", qty=1)
        db_row = _make_db_trade(
            1, "AAPL", direction="long", contracts=1, strike=157.0, expiry=date(2026, 3, 27)
        )
        report = build_reconciliation_report([broker_pos], [db_row])
        assert report.matched_count == 1
        assert report.broker_only_count == 0
        assert report.db_only_count == 0
        assert report.qty_mismatch_count == 0
        assert report.items == []

    def test_broker_only_position_detected(self):
        broker_pos = _make_broker_position("AAPL260327C00157000", qty=2)
        report = build_reconciliation_report([broker_pos], [])
        assert report.broker_only_count == 1
        assert report.matched_count == 0
        assert len(report.items) == 1
        assert report.items[0].issue_type == "broker_only_position"
        assert report.items[0].action == "adopt_into_db"

    def test_db_only_trade_detected(self):
        db_row = _make_db_trade(1, "AAPL", strike=157.0, expiry=date(2026, 3, 27))
        report = build_reconciliation_report([], [db_row])
        assert report.db_only_count == 1
        assert len(report.items) == 1
        assert report.items[0].issue_type == "db_only_open_trade"
        assert report.items[0].action == "manual_review"

    def test_quantity_mismatch_detected(self):
        broker_pos = _make_broker_position("AAPL260327C00157000", qty=3)
        db_row = _make_db_trade(
            1, "AAPL", direction="long", contracts=2, strike=157.0, expiry=date(2026, 3, 27)
        )
        report = build_reconciliation_report([broker_pos], [db_row])
        assert report.qty_mismatch_count == 1
        assert report.matched_count == 0
        assert len(report.items) == 1
        assert report.items[0].issue_type == "quantity_mismatch"
        assert report.items[0].broker_qty == 3
        assert report.items[0].db_qty == 2

    def test_unrecognized_broker_position_counted_as_unsupported(self):
        bad_pos = _make_broker_position("NOT_OCC_FORMAT", asset_class="option")
        report = build_reconciliation_report([bad_pos], [])
        assert report.unsupported_count == 1
        assert report.broker_only_count == 0
        assert report.items[0].issue_type == "unsupported_broker_position"
        assert report.items[0].action == "manual_review"

    def test_multiple_positions_mixed_outcomes(self):
        # matched AAPL, broker-only SPY, db-only MSFT
        broker_aapl = _make_broker_position("AAPL260327C00157000", qty=1)
        broker_spy = _make_broker_position("SPY260417P00550000", qty=2)
        db_aapl = _make_db_trade(
            1, "AAPL", direction="long", contracts=1, strike=157.0, expiry=date(2026, 3, 27)
        )
        db_msft = _make_db_trade(
            2,
            "MSFT",
            direction="long",
            contracts=1,
            strike=390.0,
            expiry=date(2026, 3, 27),
            option_contract="MSFT260327P00390000",
            option_type="put",
        )

        report = build_reconciliation_report([broker_aapl, broker_spy], [db_aapl, db_msft])
        assert report.matched_count == 1
        assert report.broker_only_count == 1
        assert report.db_only_count == 1

    def test_short_broker_position_matched_against_short_db_trade(self):
        # Broker: qty=-1 (short option); DB: direction=short, contracts=1 → signed=-1
        broker_pos = _make_broker_position("AAPL260327C00157000", qty=-1)
        db_row = _make_db_trade(
            1, "AAPL", direction="short", contracts=1, strike=157.0, expiry=date(2026, 3, 27)
        )
        report = build_reconciliation_report([broker_pos], [db_row])
        assert report.matched_count == 1
        assert report.qty_mismatch_count == 0

    def test_credit_spread_long_leg_matches_same_open_trade(self):
        short_leg = _make_broker_position("SOXS260508C00020000", qty=-8, avg_entry_price=1.58)
        long_leg = _make_broker_position("SOXS260508C00025000", qty=8, avg_entry_price=0.85)
        db_row = _make_db_trade(
            9,
            "SOXS",
            direction="short",
            option_type="call",
            contracts=8,
            strike=20.0,
            expiry=date(2026, 5, 8),
            option_contract="SOXS 20260508 20.0 C",
            entry_price=0.73,
            fingerprint={
                "is_credit_spread": True,
                "credit_spread_right": "C",
                "credit_spread_short_strike": 20.0,
                "credit_spread_long_strike": 25.0,
                "credit_spread_spread_width": 5.0,
                "credit_spread_net_credit": 0.73,
            },
        )

        report = build_reconciliation_report([short_leg, long_leg], [db_row])

        assert report.matched_count == 2
        assert report.broker_only_count == 0
        assert report.qty_mismatch_count == 0

    def test_credit_spread_long_leg_matches_when_fingerprint_is_json_string(self):
        short_leg = _make_broker_position("SOXS260508C00020000", qty=-8, avg_entry_price=1.58)
        long_leg = _make_broker_position("SOXS260508C00025000", qty=8, avg_entry_price=0.85)
        db_row = _make_db_trade(
            10,
            "SOXS",
            direction="short",
            option_type="call",
            contracts=8,
            strike=20.0,
            expiry=date(2026, 5, 8),
            option_contract="SOXS 20260508 20.0 C",
            entry_price=0.73,
            fingerprint=json.dumps(
                {
                    "is_credit_spread": True,
                    "credit_spread_right": "C",
                    "credit_spread_long_strike": 25.0,
                }
            ),
        )

        report = build_reconciliation_report([short_leg, long_leg], [db_row])

        assert report.matched_count == 2
        assert report.broker_only_count == 0

    def test_credit_spread_partial_long_leg_does_not_also_show_as_db_only(self):
        long_leg = _make_broker_position("NKTR260515P00100000", qty=8, avg_entry_price=5.30)
        db_row = _make_db_trade(
            42,
            "NKTR",
            direction="short",
            option_type="put",
            contracts=8,
            strike=105.0,
            expiry=date(2026, 5, 15),
            option_contract="NKTR 20260515 105.0 P",
            entry_price=0.40,
            fingerprint=json.dumps(
                {
                    "is_credit_spread": True,
                    "credit_spread_right": "P",
                    "credit_spread_short_strike": 105.0,
                    "credit_spread_long_strike": 100.0,
                }
            ),
        )

        report = build_reconciliation_report([long_leg], [db_row])

        assert report.matched_count == 1
        assert report.db_only_count == 0
        assert report.broker_only_count == 0

    def test_report_summary_keys_match_dataclass_fields(self):
        report = ReconciliationReport(
            broker_position_count=2, db_open_trade_count=2, matched_count=2
        )
        summary = report.summary()
        assert "broker_position_count" in summary
        assert "matched_count" in summary
        assert "broker_only_count" in summary
        assert "db_only_count" in summary
        assert "qty_mismatch_count" in summary


# ---------------------------------------------------------------------------
# normalize_broker_position_snapshot
# ---------------------------------------------------------------------------


class TestNormalizeBrokerPositionSnapshot:
    def test_option_position_normalized_correctly(self):
        pos = _make_broker_position("AAPL260327C00157000", qty=2, avg_entry_price=5.5)
        result = normalize_broker_position_snapshot(
            pos, broker="alpaca", account_id="ACC1", service_name="run_paper"
        )
        assert result["underlying"] == "AAPL"
        assert result["asset_class"] == "option"
        assert result["option_type"] == "C"
        assert result["strike"] == pytest.approx(157.0)
        assert result["expiry"] == date(2026, 3, 27)
        assert result["qty"] == 2
        assert result["avg_entry_price"] == pytest.approx(5.5)
        assert result["service_name"] == "run_paper"
        assert result["broker"] == "alpaca"

    def test_equity_position_normalized_correctly(self):
        pos = _make_broker_position("MSFT", qty=10, avg_entry_price=390.0, asset_class="us_equity")
        result = normalize_broker_position_snapshot(
            pos, broker=None, account_id=None, service_name="run_paper"
        )
        assert result["asset_class"] == "us_equity"
        assert result["underlying"] == "MSFT"
        assert result["option_type"] is None
        assert result["expiry"] is None
        assert result["strike"] is None

    def test_unrecognized_option_symbol_falls_back_gracefully(self):
        pos = _make_broker_position("NOTANOCC", asset_class="option")
        result = normalize_broker_position_snapshot(
            pos, broker=None, account_id=None, service_name="run_paper"
        )
        # identity is None → falls back to position.asset_class and position.symbol
        assert result["symbol"] == "NOTANOCC"
