"""Tests for execution/position_truth.py — pure logic functions.

Covers: _as_utc, _normalize_reconciliation_metadata, _empty_snapshot_view_for_timestamp,
filter_latest_snapshot_batch, _broker_snapshot_identity, _resolved_row_from_broker,
_resolved_row_from_db, resolve_live_positions_view.

All DB-bound async functions (load_latest_broker_positions_view, etc.) are left to
integration tests — they add no pure logic beyond orchestrating the pure helpers here.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from execution.position_truth import (
    _as_utc,
    _broker_snapshot_identity,
    _empty_snapshot_view_for_timestamp,
    _exit_automation_status,
    _normalize_reconciliation_metadata,
    _resolved_row_from_broker,
    _resolved_row_from_db,
    _structured_trade_requires_manual_exit,
    filter_latest_snapshot_batch,
    resolve_live_positions_view,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 3, 30, 14, 0, 0, tzinfo=UTC)
_RECENT = _NOW - timedelta(minutes=5)
_STALE = _NOW - timedelta(minutes=30)


def _broker_row(
    symbol: str = "AAPL260327C00157000",
    underlying: str = "AAPL",
    asset_class: str = "option",
    qty: int = 1,
    avg_entry_price: float = 5.0,
    market_value: float = 500.0,
    unrealized_pl: float = 0.0,
    unrealized_plpc: float = 0.0,
    option_type: str | None = "C",
    expiry: date | None = date(2026, 3, 27),
    strike: float | None = 157.0,
    captured_at: datetime | None = None,
    snapshot_id: int = 1,
    broker: str = "alpaca",
    account_id: str = "ACC1",
    service_name: str = "run_paper",
    raw_payload: str = "{}",
) -> dict:
    return {
        "snapshot_id": snapshot_id,
        "symbol": symbol,
        "underlying": underlying,
        "asset_class": asset_class,
        "qty": qty,
        "avg_entry_price": avg_entry_price,
        "market_value": market_value,
        "unrealized_pl": unrealized_pl,
        "unrealized_plpc": unrealized_plpc,
        "option_type": option_type,
        "expiry": expiry,
        "strike": strike,
        "captured_at": captured_at or _RECENT,
        "broker": broker,
        "account_id": account_id,
        "service_name": service_name,
        "raw_payload": raw_payload,
    }


def _equity_broker_row(
    symbol: str = "MSFT",
    qty: int = 10,
    captured_at: datetime | None = None,
) -> dict:
    return _broker_row(
        symbol=symbol,
        underlying=symbol,
        asset_class="us_equity",
        qty=qty,
        option_type=None,
        expiry=None,
        strike=None,
        captured_at=captured_at or _RECENT,
        snapshot_id=99,
    )


def _db_trade(
    trade_id: int = 1,
    ticker: str = "AAPL",
    direction: str = "long",
    option_type: str = "call",
    option_contract: str = "AAPL260327C00157000",
    strike: float = 157.0,
    expiry: date | None = None,
    contracts: int = 1,
    entry_price: float = 5.0,
    entry_time: datetime | None = None,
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
        "structure_family": None,
        "structure_template_id": None,
        "structure_execution_mode": None,
        "structure_live_behavior": None,
        "structure_execution_ready": False,
        "structure_legs": [],
    }


# ---------------------------------------------------------------------------
# _as_utc
# ---------------------------------------------------------------------------


class TestAsUtc:
    def test_none_returns_none(self):
        assert _as_utc(None) is None

    def test_naive_datetime_gets_utc_attached(self):
        naive = datetime(2026, 3, 27, 9, 0, 0)
        result = _as_utc(naive)
        assert result.tzinfo is not None
        assert result == datetime(2026, 3, 27, 9, 0, 0, tzinfo=UTC)

    def test_utc_aware_datetime_returned_as_is(self):
        aware = datetime(2026, 3, 27, 9, 0, 0, tzinfo=UTC)
        result = _as_utc(aware)
        assert result == aware

    def test_non_utc_tz_aware_converted_to_utc(self):
        eastern = timezone(timedelta(hours=-5))
        aware = datetime(2026, 3, 27, 9, 0, 0, tzinfo=eastern)
        result = _as_utc(aware)
        assert result.tzinfo == UTC
        # 9:00 ET (-5) = 14:00 UTC
        assert result == datetime(2026, 3, 27, 14, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# _normalize_reconciliation_metadata
# ---------------------------------------------------------------------------


class TestNormalizeReconciliationMetadata:
    def test_dict_input_returned_as_copy(self):
        meta = {"key": "value", "count": 5}
        result = _normalize_reconciliation_metadata(meta)
        assert result == meta
        assert result is not meta  # independent copy

    def test_valid_json_string_parsed(self):
        result = _normalize_reconciliation_metadata(
            '{"snapshot_captured_at": "2026-03-27T14:00:00+00:00"}'
        )
        assert result == {"snapshot_captured_at": "2026-03-27T14:00:00+00:00"}

    def test_invalid_json_returns_empty_dict(self):
        result = _normalize_reconciliation_metadata("not-json{")
        assert result == {}

    def test_json_list_returns_empty_dict(self):
        # Valid JSON but not a dict at top level
        result = _normalize_reconciliation_metadata("[1, 2, 3]")
        assert result == {}

    def test_none_returns_empty_dict(self):
        result = _normalize_reconciliation_metadata(None)
        assert result == {}

    def test_integer_returns_empty_dict(self):
        result = _normalize_reconciliation_metadata(42)
        assert result == {}

    def test_empty_dict_returns_empty_dict(self):
        assert _normalize_reconciliation_metadata({}) == {}


# ---------------------------------------------------------------------------
# _empty_snapshot_view_for_timestamp
# ---------------------------------------------------------------------------


class TestEmptySnapshotViewForTimestamp:
    def test_none_captured_at_returns_missing(self):
        result = _empty_snapshot_view_for_timestamp(None)
        assert result["available"] is False
        assert result["fresh"] is False
        assert result["reason"] == "missing"
        assert result["error"] is None
        assert result["positions"] == []
        assert result["captured_at"] is None

    def test_recent_captured_at_returns_available_and_fresh(self):
        with patch("execution.position_truth.datetime") as mock_dt:
            mock_dt.now.return_value = _NOW
            result = _empty_snapshot_view_for_timestamp(_RECENT)
        assert result["available"] is True
        assert result["fresh"] is True
        assert result["reason"] is None
        assert result["positions"] == []

    def test_stale_captured_at_returns_not_available(self):
        with patch("execution.position_truth.datetime") as mock_dt:
            mock_dt.now.return_value = _NOW
            result = _empty_snapshot_view_for_timestamp(_STALE)
        assert result["available"] is False
        assert result["fresh"] is False
        assert result["reason"] == "stale"

    def test_naive_captured_at_normalised_to_utc(self):
        naive_recent = _RECENT.replace(tzinfo=None)
        with patch("execution.position_truth.datetime") as mock_dt:
            mock_dt.now.return_value = _NOW
            result = _empty_snapshot_view_for_timestamp(naive_recent)
        # naive is attached as UTC → recent → fresh
        assert result["available"] is True


# ---------------------------------------------------------------------------
# filter_latest_snapshot_batch
# ---------------------------------------------------------------------------


class TestFilterLatestSnapshotBatch:
    def test_empty_input_returns_empty_list(self):
        assert filter_latest_snapshot_batch([]) == []

    def test_single_row_returned_unchanged(self):
        row = _broker_row(captured_at=_RECENT)
        result = filter_latest_snapshot_batch([row])
        assert result == [row]

    def test_only_latest_batch_kept(self):
        old = _broker_row(symbol="AAPL260327C00157000", captured_at=_STALE, snapshot_id=1)
        new = _broker_row(symbol="SPY260417P00550000", captured_at=_RECENT, snapshot_id=2)
        result = filter_latest_snapshot_batch([old, new])
        assert len(result) == 1
        assert result[0]["snapshot_id"] == 2

    def test_multiple_rows_in_same_batch_all_returned(self):
        r1 = _broker_row(symbol="AAPL260327C00157000", captured_at=_RECENT, snapshot_id=1)
        r2 = _broker_row(symbol="SPY260417P00550000", captured_at=_RECENT, snapshot_id=2)
        result = filter_latest_snapshot_batch([r1, r2])
        assert len(result) == 2

    def test_older_rows_from_same_underlying_filtered_out(self):
        old = _broker_row(symbol="AAPL260327C00157000", captured_at=_STALE, snapshot_id=1)
        new1 = _broker_row(symbol="AAPL260327C00157000", captured_at=_RECENT, snapshot_id=2)
        new2 = _broker_row(symbol="MSFT260327C00390000", captured_at=_RECENT, snapshot_id=3)
        result = filter_latest_snapshot_batch([old, new1, new2])
        assert len(result) == 2
        ids = {r["snapshot_id"] for r in result}
        assert ids == {2, 3}


# ---------------------------------------------------------------------------
# _broker_snapshot_identity
# ---------------------------------------------------------------------------


class TestBrokerSnapshotIdentity:
    def test_option_row_produces_canonical_tuple(self):
        row = _broker_row(
            underlying="AAPL",
            asset_class="option",
            expiry=date(2026, 3, 27),
            strike=157.0,
            option_type="C",
        )
        key = _broker_snapshot_identity(row)
        assert key == ("option", "AAPL", "2026-03-27", 157.0, "C")

    def test_us_option_asset_class_treated_as_option(self):
        row = _broker_row(
            underlying="SPY",
            asset_class="us_option",
            expiry=date(2026, 4, 17),
            strike=550.0,
            option_type="P",
        )
        key = _broker_snapshot_identity(row)
        assert key[0] == "option"

    def test_equity_row_produces_equity_tuple(self):
        row = _equity_broker_row("MSFT")
        key = _broker_snapshot_identity(row)
        assert key == ("us_equity", "MSFT", None, None, None)

    def test_strike_rounded_to_three_decimals(self):
        row = _broker_row(underlying="X", strike=157.5001, option_type="C", expiry=date(2026, 1, 1))
        key = _broker_snapshot_identity(row)
        assert key[3] == pytest.approx(157.5)


# ---------------------------------------------------------------------------
# _resolved_row_from_broker
# ---------------------------------------------------------------------------


class TestResolvedRowFromBroker:
    def test_option_row_sets_expected_fields(self):
        row = _broker_row(
            symbol="AAPL260327C00157000",
            underlying="AAPL",
            qty=2,
            avg_entry_price=5.5,
            unrealized_pl=100.0,
            option_type="C",
            expiry=date(2026, 3, 27),
            strike=157.0,
            snapshot_id=42,
        )
        result = _resolved_row_from_broker(row)
        assert result["ticker"] == "AAPL"
        assert result["asset_class"] == "option"
        assert result["option_type"] == "call"
        assert result["strike"] == pytest.approx(157.0)
        assert result["expiry"] == "2026-03-27"
        assert result["entry_price"] == pytest.approx(5.5)
        assert result["broker_qty"] == 2
        assert result["broker_symbol"] == "AAPL260327C00157000"
        assert result["broker_snapshot_id"] == 42
        assert result["unrealized_pl"] == pytest.approx(100.0)
        assert result["trade_id"] is None
        assert result["db_qty"] is None

    def test_put_option_row_labeled_correctly(self):
        row = _broker_row(option_type="P")
        result = _resolved_row_from_broker(row)
        assert result["option_type"] == "put"

    def test_equity_row_has_no_expiry(self):
        row = _equity_broker_row("MSFT")
        result = _resolved_row_from_broker(row)
        assert result["asset_class"] == "us_equity"
        assert result["expiry"] == ""
        assert result["strike"] is None

    def test_short_position_has_negative_broker_qty(self):
        row = _broker_row(qty=-1)
        result = _resolved_row_from_broker(row)
        assert result["broker_qty"] == -1
        assert result["exit_automation_status"] == "broker_only_unknown"


# ---------------------------------------------------------------------------
# _resolved_row_from_db
# ---------------------------------------------------------------------------


class TestResolvedRowFromDb:
    def test_call_option_trade(self):
        row = _db_trade(
            trade_id=1,
            ticker="AAPL",
            option_type="call",
            strike=157.0,
            expiry=date(2026, 3, 27),
            contracts=2,
        )
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="matched")
        assert result["trade_id"] == 1
        assert result["ticker"] == "AAPL"
        assert result["asset_class"] == "option"
        assert result["option_type"] == "call"
        assert result["strike"] == pytest.approx(157.0)
        assert result["expiry"] == "2026-03-27"
        assert result["db_qty"] == 2  # long, 2 contracts
        assert result["resolution_status"] == "matched"
        assert result["source"] == "db_open_trades"
        assert result["broker_qty"] is None
        assert result["broker_snapshot_id"] is None

    def test_put_option_trade_option_type(self):
        row = _db_trade(option_type="put")
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="db_only")
        assert result["option_type"] == "put"

    def test_option_type_c_mapped_to_call(self):
        row = _db_trade(option_type="c")
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="db_only")
        assert result["option_type"] == "call"

    def test_option_type_p_mapped_to_put(self):
        row = _db_trade(option_type="p")
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="db_only")
        assert result["option_type"] == "put"

    def test_stock_trade_empty_option_type(self):
        row = _db_trade(option_type="stk", expiry=None, strike=None, option_contract="STOCK:AAPL")
        row["expiry"] = None
        result = _resolved_row_from_db(
            row, source="db_open_trades", resolution_status="broker_truth_unavailable"
        )
        assert result["option_type"] == ""
        assert result["asset_class"] == "us_equity"

    def test_short_trade_has_negative_db_qty(self):
        row = _db_trade(direction="short", contracts=3)
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="db_only")
        assert result["db_qty"] == -3

    def test_resolution_status_and_trust_flags_propagated(self):
        row = _db_trade()
        result = _resolved_row_from_db(
            row, source="db_open_trades", resolution_status="broker_truth_unavailable"
        )
        assert result["resolution_status"] == "broker_truth_unavailable"
        assert result["quantity_trusted"] is False

    def test_structure_metadata_propagated_when_present(self):
        row = _db_trade()
        row["structure_family"] = "debit_spread"
        row["structure_template_id"] = "bull_call_debit"
        row["structure_execution_mode"] = "deferred_multi_leg_candidate"
        row["structure_live_behavior"] = "legacy_fallback"
        row["structure_execution_ready"] = False
        result = _resolved_row_from_db(row, source="db_open_trades", resolution_status="matched")
        assert result["structure_family"] == "debit_spread"
        assert result["structure_template_id"] == "bull_call_debit"
        assert result["structure_execution_mode"] == "deferred_multi_leg_candidate"
        assert result["structure_live_behavior"] == "legacy_fallback"
        assert result["structure_execution_ready"] is False
        assert result["safe_for_automation"] is False
        assert result["exit_automation_status"] == "structured_plan_pending"


class TestStructuredExitScaffolding:
    def test_structured_trade_requires_manual_exit_when_family_present(self):
        assert _structured_trade_requires_manual_exit({"structure_family": "debit_spread"}) is True
        assert _structured_trade_requires_manual_exit({"structure_family": ""}) is False

    def test_exit_automation_status_for_structured_ready_trade(self):
        status = _exit_automation_status(
            {
                "structure_family": "debit_spread",
                "structure_execution_ready": True,
            }
        )
        assert status == "structured_exit_not_enabled"

    def test_exit_automation_status_for_legacy_trade(self):
        status = _exit_automation_status({"structure_family": None})
        assert status == "legacy_single_leg_ready"


# ---------------------------------------------------------------------------
# resolve_live_positions_view
# ---------------------------------------------------------------------------


class TestResolveLivePositionsView:
    def _snapshot_view(self, positions: list, available: bool = True, fresh: bool = True) -> dict:
        return {
            "available": available,
            "fresh": fresh,
            "reason": None if available else "stale",
            "error": None,
            "captured_at": _RECENT,
            "positions": positions,
        }

    def test_unavailable_snapshot_returns_all_db_trades_as_broker_truth_unavailable(self):
        db_row = _db_trade(1, "AAPL")
        snap = self._snapshot_view([], available=False, fresh=False)
        result = resolve_live_positions_view(snap, [db_row])
        assert result["available"] is False
        assert len(result["positions"]) == 1
        assert result["positions"][0]["resolution_status"] == "broker_truth_unavailable"

    def test_matched_position_has_correct_flags(self):
        broker = _broker_row("AAPL260327C00157000", underlying="AAPL", qty=1)
        db_row = _db_trade(
            1, "AAPL", direction="long", contracts=1, expiry=date(2026, 3, 27), strike=157.0
        )
        snap = self._snapshot_view([broker])
        result = resolve_live_positions_view(snap, [db_row])
        assert result["available"] is True
        positions = result["positions"]
        assert len(positions) == 1
        pos = positions[0]
        assert pos["resolution_status"] == "matched"
        assert pos["quantity_trusted"] is True
        assert pos["safe_for_automation"] is True
        assert pos["trade_id"] == 1

    def test_matched_structured_position_not_safe_for_automation(self):
        broker = _broker_row("AAPL260327C00157000", underlying="AAPL", qty=1)
        db_row = _db_trade(
            1, "AAPL", direction="long", contracts=1, expiry=date(2026, 3, 27), strike=157.0
        )
        db_row["structure_family"] = "debit_spread"
        db_row["structure_template_id"] = "bull_call_debit"
        db_row["structure_execution_mode"] = "deferred_multi_leg_candidate"
        db_row["structure_live_behavior"] = "legacy_fallback"
        db_row["structure_legs"] = [
            {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
            {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
        ]
        snap = self._snapshot_view([broker])
        result = resolve_live_positions_view(snap, [db_row])
        pos = result["positions"][0]
        assert pos["resolution_status"] == "matched"
        assert pos["quantity_trusted"] is True
        assert pos["safe_for_automation"] is False
        assert pos["exit_automation_status"] == "structured_plan_pending"
        assert len(pos["structure_legs"]) == 2

    def test_broker_only_position_detected(self):
        broker = _broker_row(
            "SPY260417P00550000",
            underlying="SPY",
            option_type="P",
            expiry=date(2026, 4, 17),
            strike=550.0,
            qty=2,
        )
        snap = self._snapshot_view([broker])
        result = resolve_live_positions_view(snap, [])
        positions = result["positions"]
        assert len(positions) == 1
        assert positions[0]["resolution_status"] == "broker_only"
        assert positions[0]["safe_for_automation"] is False
        assert positions[0]["quantity_trusted"] is True

    def test_db_only_trade_detected(self):
        db_row = _db_trade(2, "MSFT", expiry=date(2026, 3, 27), strike=390.0, option_type="put")
        snap = self._snapshot_view([])
        result = resolve_live_positions_view(snap, [db_row])
        positions = result["positions"]
        assert len(positions) == 1
        assert positions[0]["resolution_status"] == "db_only"
        assert positions[0]["trade_id"] == 2

    def test_quantity_mismatch_detected(self):
        broker = _broker_row("AAPL260327C00157000", underlying="AAPL", qty=3)
        db_row = _db_trade(
            1, "AAPL", direction="long", contracts=2, expiry=date(2026, 3, 27), strike=157.0
        )
        snap = self._snapshot_view([broker])
        result = resolve_live_positions_view(snap, [db_row])
        positions = result["positions"]
        assert len(positions) == 1
        pos = positions[0]
        assert pos["resolution_status"] == "quantity_mismatch"
        assert pos["quantity_trusted"] is False
        assert pos["safe_for_automation"] is False
        assert pos["broker_qty"] == 3
        assert pos["db_qty"] == 2

    def test_mixed_outcomes_all_accounted_for(self):
        # AAPL: matched, SPY: broker_only, MSFT: db_only
        broker_aapl = _broker_row(
            "AAPL260327C00157000",
            underlying="AAPL",
            qty=1,
            expiry=date(2026, 3, 27),
            strike=157.0,
            snapshot_id=1,
        )
        broker_spy = _broker_row(
            "SPY260417P00550000",
            underlying="SPY",
            option_type="P",
            expiry=date(2026, 4, 17),
            strike=550.0,
            qty=2,
            snapshot_id=2,
        )
        db_aapl = _db_trade(1, "AAPL", contracts=1, expiry=date(2026, 3, 27), strike=157.0)
        db_msft = _db_trade(
            2,
            "MSFT",
            option_type="put",
            contracts=1,
            expiry=date(2026, 3, 27),
            strike=390.0,
            option_contract="MSFT260327P00390000",
        )

        snap = self._snapshot_view([broker_aapl, broker_spy])
        result = resolve_live_positions_view(snap, [db_aapl, db_msft])
        positions = result["positions"]
        assert len(positions) == 3

        statuses = {p["resolution_status"] for p in positions}
        assert "matched" in statuses
        assert "broker_only" in statuses
        assert "db_only" in statuses

    def test_empty_inputs_returns_empty_positions(self):
        snap = self._snapshot_view([])
        result = resolve_live_positions_view(snap, [])
        assert result["available"] is True
        assert result["positions"] == []

    def test_short_broker_position_matched_against_short_db_trade(self):
        broker = _broker_row("AAPL260327C00157000", underlying="AAPL", qty=-1)
        db_row = _db_trade(
            1, "AAPL", direction="short", contracts=1, expiry=date(2026, 3, 27), strike=157.0
        )
        snap = self._snapshot_view([broker])
        result = resolve_live_positions_view(snap, [db_row])
        assert result["positions"][0]["resolution_status"] == "matched"
