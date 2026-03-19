from datetime import date, datetime, timezone

import pytest

from data.brokers.base import BrokerPosition
from execution.reconciliation import (
    StartupReconciliationService,
    broker_identity,
    build_reconciliation_report,
    db_trade_identity,
    parse_occ_option_symbol,
    signed_db_quantity,
)


def _db_trade(
    *,
    trade_id: int,
    ticker: str,
    direction: str,
    option_type: str,
    strike: float | None,
    expiry: date | None,
    contracts: int,
):
    return {
        "trade_id": trade_id,
        "ticker": ticker,
        "direction": direction,
        "option_type": option_type,
        "option_contract": f"{ticker}:{trade_id}",
        "strike": strike,
        "expiry": expiry,
        "contracts": contracts,
        "entry_price": 100.0,
        "entry_time": datetime.now(timezone.utc),
    }


class TestStartupReconciliation:
    def test_occ_parser_decodes_option_contract(self):
        identity = parse_occ_option_symbol("PFE260417C00028000")
        assert identity is not None
        assert identity.asset_class == "option"
        assert identity.ticker == "PFE"
        assert identity.expiry == date(2026, 4, 17)
        assert identity.strike == 28.0
        assert identity.option_side == "C"

    def test_db_trade_identity_handles_stock_and_option(self):
        stock = _db_trade(
            trade_id=1,
            ticker="AMZN",
            direction="long",
            option_type="stk",
            strike=214.16,
            expiry=None,
            contracts=230,
        )
        option = _db_trade(
            trade_id=2,
            ticker="PFE",
            direction="short",
            option_type="put",
            strike=28.0,
            expiry=date(2026, 4, 17),
            contracts=3,
        )

        assert db_trade_identity(stock).as_key() == ("us_equity", "AMZN", None, None, None)
        assert db_trade_identity(option).as_key() == ("option", "PFE", "2026-04-17", 28.0, "P")
        assert signed_db_quantity(option) == -3

    def test_broker_identity_treats_us_option_as_option_contract(self):
        broker_pos = BrokerPosition(
            symbol="MSFT260327P00390000",
            qty=-1,
            avg_entry_price=5.50,
            market_value=-630,
            unrealized_pl=-80,
            unrealized_plpc=-0.145,
            asset_class="us_option",
        )

        identity = broker_identity(broker_pos)

        assert identity is not None
        assert identity.asset_class == "option"
        assert identity.ticker == "MSFT"
        assert identity.expiry == date(2026, 3, 27)
        assert identity.strike == 390.0
        assert identity.option_side == "P"

    def test_report_classifies_matches_and_mismatches(self):
        broker_positions = [
            BrokerPosition(
                symbol="AMZN",
                qty=230,
                avg_entry_price=214.16,
                market_value=48000,
                unrealized_pl=-500,
                unrealized_plpc=-0.01,
                asset_class="us_equity",
            ),
            BrokerPosition(
                symbol="PFE260417C00028000",
                qty=2,
                avg_entry_price=1.25,
                market_value=250,
                unrealized_pl=10,
                unrealized_plpc=0.04,
                asset_class="option",
            ),
            BrokerPosition(
                symbol="MSFT260417P00390000",
                qty=-1,
                avg_entry_price=2.10,
                market_value=-210,
                unrealized_pl=-15,
                unrealized_plpc=-0.07,
                asset_class="option",
            ),
        ]
        db_trades = [
            _db_trade(
                trade_id=10,
                ticker="AMZN",
                direction="long",
                option_type="stk",
                strike=214.16,
                expiry=None,
                contracts=230,
            ),
            _db_trade(
                trade_id=11,
                ticker="PFE",
                direction="long",
                option_type="call",
                strike=28.0,
                expiry=date(2026, 4, 17),
                contracts=1,
            ),
            _db_trade(
                trade_id=12,
                ticker="NVDA",
                direction="long",
                option_type="stk",
                strike=182.9,
                expiry=None,
                contracts=270,
            ),
        ]

        report = build_reconciliation_report(broker_positions, db_trades)

        assert report.matched_count == 1
        assert report.qty_mismatch_count == 1
        assert report.db_only_count == 1
        assert report.broker_only_count == 1

        issue_types = {(item.issue_type, item.identity.ticker) for item in report.items}
        assert ("quantity_mismatch", "PFE") in issue_types
        assert ("db_only_open_trade", "NVDA") in issue_types
        assert ("broker_only_position", "MSFT") in issue_types

    def test_report_does_not_schedule_us_option_for_stock_adoption(self):
        broker_positions = [
            BrokerPosition(
                symbol="MSFT260327P00390000",
                qty=-1,
                avg_entry_price=5.50,
                market_value=-630,
                unrealized_pl=-80,
                unrealized_plpc=-0.145,
                asset_class="us_option",
            ),
        ]

        report = build_reconciliation_report(broker_positions, [])

        assert report.broker_only_count == 1
        assert len(report.items) == 1
        item = report.items[0]
        assert item.identity.asset_class == "option"
        assert item.identity.ticker == "MSFT"
        assert item.action == "adopt_into_db"

    def test_report_marks_malformed_us_option_symbol_for_manual_review(self):
        broker_positions = [
            BrokerPosition(
                symbol="NOT_A_VALID_OPTION",
                qty=1,
                avg_entry_price=1.0,
                market_value=100,
                unrealized_pl=0,
                unrealized_plpc=0.0,
                asset_class="us_option",
            ),
        ]

        report = build_reconciliation_report(broker_positions, [])

        assert report.unsupported_count == 1
        assert len(report.items) == 1
        item = report.items[0]
        assert item.issue_type == "unsupported_broker_position"
        assert item.action == "manual_review"
        assert item.identity.asset_class == "us_option"

    @pytest.mark.asyncio
    async def test_reconcile_startup_adopts_broker_only_option(self, monkeypatch):
        service = StartupReconciliationService()
        broker_positions = [
            BrokerPosition(
                symbol="MSFT260327P00390000",
                qty=-1,
                avg_entry_price=5.50,
                market_value=-630,
                unrealized_pl=-80,
                unrealized_plpc=-0.145,
                asset_class="us_option",
            ),
        ]

        adopt_calls = []

        async def fake_ensure_schema():
            return None

        async def fake_fetch(_query):
            return []

        async def fake_adopt(item, *, mode):
            adopt_calls.append(item.identity.ticker)
            return 77

        async def fake_persist(_report, mode="startup"):
            return None

        monkeypatch.setattr(service, "ensure_schema", fake_ensure_schema)
        monkeypatch.setattr("execution.reconciliation.db.fetch", fake_fetch)
        monkeypatch.setattr(service, "_adopt_broker_option_position", fake_adopt)
        monkeypatch.setattr(service, "_persist_report", fake_persist)

        report = await service.reconcile_startup_positions(broker_positions)

        assert adopt_calls == ["MSFT"]
        assert report.repair_actions_count == 1
        assert report.items[0].db_trade_id == 77
        assert report.items[0].action == "adopted_into_db"

    @pytest.mark.asyncio
    async def test_reconcile_runtime_does_not_adopt_broker_only_option(self, monkeypatch):
        service = StartupReconciliationService()
        broker_positions = [
            BrokerPosition(
                symbol="MSFT260327P00390000",
                qty=-1,
                avg_entry_price=5.50,
                market_value=-630,
                unrealized_pl=-80,
                unrealized_plpc=-0.145,
                asset_class="us_option",
            ),
        ]

        adopt_calls = []

        async def fake_ensure_schema():
            return None

        async def fake_fetch(_query):
            return []

        async def fake_adopt(item, *, mode):
            adopt_calls.append((item.identity.ticker, mode))
            return 77

        async def fake_persist(_report, mode="runtime"):
            return None

        monkeypatch.setattr(service, "ensure_schema", fake_ensure_schema)
        monkeypatch.setattr("execution.reconciliation.db.fetch", fake_fetch)
        monkeypatch.setattr(service, "_adopt_broker_option_position", fake_adopt)
        monkeypatch.setattr(service, "_persist_report", fake_persist)

        report = await service.reconcile_runtime_positions(broker_positions)

        assert adopt_calls == []
        assert report.repair_actions_count == 0
        assert report.items[0].action == "adopt_into_db"
