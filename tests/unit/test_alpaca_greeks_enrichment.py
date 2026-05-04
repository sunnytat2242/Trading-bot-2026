"""
Unit tests for Alpaca option chain Greeks enrichment.

Alpaca's options snapshot endpoint returns None for delta/gamma/theta/vega on a
significant fraction of contracts. _enrich_missing_greeks fills those gaps via
local BSM (py_vollib). Tests verify:

  - missing fields get filled when IV is available
  - existing broker-provided Greeks are preserved
  - snapshots without IV are left untouched (None ≠ 0.0 downstream)
  - expired contracts are skipped
  - get_option_chain wires the enrichment in end-to-end
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from data.brokers.alpaca import AlpacaBroker, _enrich_missing_greeks
from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot


def _make_snap(
    *,
    right: str = "C",
    strike: float = 150.0,
    expiry: date | None = None,
    iv: float | None = 0.25,
    delta: float | None = None,
    gamma: float | None = None,
    theta: float | None = None,
    vega: float | None = None,
) -> OptionSnapshot:
    if expiry is None:
        expiry = date.today() + timedelta(days=30)
    contract = OptionContract(
        underlying="AAPL",
        contract_id=f"AAPL_{strike}_{right}",
        expiry=expiry,
        strike=strike,
        right=right,
    )
    return OptionSnapshot(
        contract=contract,
        iv=iv,
        delta=delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
    )


class TestEnrichMissingGreeks:
    def test_fills_all_missing_when_iv_present(self):
        snap = _make_snap()
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 1
        assert snap.delta is not None
        assert snap.gamma is not None
        assert snap.theta is not None
        assert snap.vega is not None
        # ATM 30-DTE call delta should land near 0.5
        assert 0.45 < snap.delta < 0.65

    def test_put_delta_negative(self):
        snap = _make_snap(right="P")
        _enrich_missing_greeks([snap], underlying_price=150.0)
        assert snap.delta is not None
        assert snap.delta < 0

    def test_preserves_broker_provided_values(self):
        snap = _make_snap(delta=0.42, gamma=0.05)  # broker gave us delta+gamma
        _enrich_missing_greeks([snap], underlying_price=150.0)
        # Broker values must be preserved verbatim
        assert snap.delta == 0.42
        assert snap.gamma == 0.05
        # Missing ones get filled
        assert snap.theta is not None
        assert snap.vega is not None

    def test_skips_when_iv_missing(self):
        """No IV → can't compute Greeks → leave fields as None."""
        snap = _make_snap(iv=None)
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 0
        assert snap.delta is None
        assert snap.gamma is None
        assert snap.theta is None
        assert snap.vega is None

    def test_skips_when_iv_zero(self):
        snap = _make_snap(iv=0.0)
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 0
        assert snap.delta is None

    def test_skips_expired_contract(self):
        snap = _make_snap(expiry=date.today() - timedelta(days=1))
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 0
        assert snap.delta is None

    def test_skips_zero_dte_contract(self):
        snap = _make_snap(expiry=date.today())
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 0
        assert snap.delta is None

    def test_skips_when_all_greeks_already_present(self):
        snap = _make_snap(delta=0.5, gamma=0.02, theta=-0.05, vega=0.1)
        filled = _enrich_missing_greeks([snap], underlying_price=150.0)
        assert filled == 0
        # Values unchanged
        assert snap.delta == 0.5
        assert snap.gamma == 0.02

    def test_skips_when_underlying_price_invalid(self):
        snap = _make_snap()
        assert _enrich_missing_greeks([snap], underlying_price=0.0) == 0
        assert _enrich_missing_greeks([snap], underlying_price=-5.0) == 0
        assert snap.delta is None

    def test_empty_chain_returns_zero(self):
        assert _enrich_missing_greeks([], underlying_price=150.0) == 0

    def test_partial_fill_counts_each_snapshot_once(self):
        snaps = [_make_snap(), _make_snap(strike=155), _make_snap(iv=None)]
        filled = _enrich_missing_greeks(snaps, underlying_price=150.0)
        # Two get enriched (the third has no IV)
        assert filled == 2


class TestGetOptionChainEnrichmentWireUp:
    """End-to-end: get_option_chain should call enrichment automatically."""

    @pytest.mark.asyncio
    async def test_enrichment_wired_in(self, monkeypatch):
        broker = AlpacaBroker.__new__(AlpacaBroker)  # bypass __init__
        broker._alpaca = None  # type: ignore[attr-defined]

        expiry_str = (date.today() + timedelta(days=30)).strftime("%y%m%d")
        contract_sym = f"AAPL{expiry_str}C00150000"

        # Fake Alpaca response: IV present, all Greeks missing.
        body = {
            "snapshots": {
                contract_sym: {
                    "latestQuote": {"bp": 1.0, "ap": 1.1, "t": None},
                    "latestTrade": {"p": 1.05, "t": None},
                    "dailyBar": {"v": 100},
                    "openInterest": 500,
                    "impliedVolatility": 0.30,
                    # No "greeks" key → delta/gamma/theta/vega all None
                }
            },
            "next_page_token": None,
        }

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class _FakeClient:
            async def get(self, *args, **kwargs):
                return _FakeResp(body)

        async def _fake_data_client():
            return _FakeClient()

        broker._alpaca = type(  # type: ignore[attr-defined]
            "_Stub", (), {"data_client": staticmethod(_fake_data_client)}
        )()

        # Stub get_snapshots to return a known underlying price.
        async def _fake_get_snapshots(symbols):
            return {
                symbols[0]: BrokerSnapshot(
                    symbol=symbols[0], last=150.0, bid=149.95, ask=150.05, volume=0
                )
            }

        monkeypatch.setattr(broker, "get_snapshots", _fake_get_snapshots)

        chain = await broker.get_option_chain("AAPL")

        assert len(chain) == 1
        snap = chain[0]
        assert snap.iv == pytest.approx(0.30)
        # Enrichment must have populated all Greeks
        assert snap.delta is not None
        assert snap.gamma is not None
        assert snap.theta is not None
        assert snap.vega is not None
        assert 0.4 < snap.delta < 0.7  # ATM 30-DTE call

    @pytest.mark.asyncio
    async def test_no_underlying_fetch_when_chain_complete(self, monkeypatch):
        """If broker already returned all Greeks, skip the underlying snapshot fetch."""
        broker = AlpacaBroker.__new__(AlpacaBroker)
        snap = _make_snap(delta=0.5, gamma=0.02, theta=-0.05, vega=0.1)

        get_snapshots_mock = AsyncMock()
        monkeypatch.setattr(broker, "get_snapshots", get_snapshots_mock)

        await broker._enrich_chain_greeks("AAPL", [snap])

        get_snapshots_mock.assert_not_called()
        assert snap.delta == 0.5
