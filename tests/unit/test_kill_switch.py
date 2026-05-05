"""
Regression tests for risk.kill_switch.KillSwitch.

The 2026-05-01 SPY 724C incident: kill switch tripped at -$4,540 when the
real broker-reported day loss was only -$2,114 (~2× the truth). Root cause:
on_fill INCREMENTED daily_realized_pnl by execution.realizedPNL while
_refresh_pnl_from_account OVERWROTE it from portfolio_history (which already
booked the same fill). The two paths double-counted closing-trade losses on
Alpaca.

Fix (Option A): on_fill now always calls _refresh_pnl_from_account; the
event-driven increment path is removed. Broker is the sole source of truth.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from risk.kill_switch import KillSwitch


class _FakeBroker:
    """Minimal stand-in for execution_broker."""

    def __init__(self, realized: float, unrealized: float, equity: float):
        self.is_connected = True
        self._pnl = SimpleNamespace(daily_realized_pnl=realized, daily_unrealized_pnl=unrealized)
        self._equity = equity

    async def get_pnl(self):
        return self._pnl

    async def get_account(self):
        return SimpleNamespace(equity=self._equity)


@pytest.mark.asyncio
async def test_on_fill_does_not_double_count_realized_loss():
    """
    Critical: a closing fill that booked a -$2,366 realized loss must NOT be
    added on top of broker-reported P&L that already reflects the same loss.

    Pre-fix bug: ``daily_realized_pnl += execution.realizedPNL`` after a
    refresh would yield ~2× the loss. Post-fix: only the refresh runs,
    so the value matches the broker exactly.
    """
    ks = KillSwitch()
    # Simulate broker state: SPY 724C exit just booked. portfolio_history
    # already reflects the realized loss; only INTC remains unrealized.
    broker = _FakeBroker(realized=-2128.0, unrealized=-200.0, equity=87306.0)

    fake_fill = MagicMock()
    fake_fill.execution.realizedPNL = -2366.0
    fill_data = {"fill": fake_fill, "trade": MagicMock()}

    with patch("data.execution.execution_broker", broker):
        await ks.on_fill(fill_data)

    # daily_realized must equal broker's value, NOT broker + execution.realizedPNL
    assert ks.daily_realized_pnl == -2128.0, (
        f"on_fill double-counted: realized={ks.daily_realized_pnl} "
        f"expected -2128.0 (broker truth, not broker + fill.realizedPNL)"
    )
    assert ks.daily_unrealized_pnl == -200.0
    # kill_switch_pnl = realized + min(unrealized, 0) = -2128 + -200 = -2328
    assert ks.kill_switch_pnl == pytest.approx(-2328.0)


@pytest.mark.asyncio
async def test_on_fill_with_no_fill_object_still_refreshes():
    """on_fill without a structured fill payload still pulls broker P&L."""
    ks = KillSwitch()
    broker = _FakeBroker(realized=-500.0, unrealized=-50.0, equity=90000.0)

    with patch("data.execution.execution_broker", broker):
        await ks.on_fill({})  # empty fill_data — historic IBKR fallback path

    assert ks.daily_realized_pnl == -500.0
    assert ks.daily_unrealized_pnl == -50.0


@pytest.mark.asyncio
async def test_breach_uses_broker_pnl_only():
    """End-to-end: breach detection should fire only when broker truth crosses cap."""
    ks = KillSwitch()
    broker = _FakeBroker(realized=-2128.0, unrealized=-200.0, equity=87306.0)

    with (
        patch("data.execution.execution_broker", broker),
        patch("risk.kill_switch.settings") as mock_settings,
    ):
        mock_settings.risk.daily_loss_cap_pct = 0.05  # 5%
        mock_settings.is_paper = True
        # cap = 87306 * 0.05 = 4365.30  →  pnl=-2328 is NOT a breach
        await ks._refresh_pnl_from_account()
        assert ks.is_breached(broker._equity) is False, (
            f"False breach with broker-truth pnl={ks.kill_switch_pnl} "
            f"vs cap=-${broker._equity * 0.05:.2f} — pre-fix would have tripped here"
        )


@pytest.mark.asyncio
async def test_injected_broker_isolates_from_global_singleton():
    """
    KillSwitch(broker=...) routes all queries to the injected broker, ignoring
    the global execution_broker. Required for the dedicated index account
    instance in IndexReactionRuntime.
    """
    injected = _FakeBroker(realized=-3000.0, unrealized=-500.0, equity=80000.0)
    global_broker = _FakeBroker(realized=0.0, unrealized=0.0, equity=80000.0)
    ks = KillSwitch(broker=injected, persist=False, name="test_account")

    # Even when the global broker reports flat P&L, the injected broker's
    # losses must dominate.
    with patch("data.execution.execution_broker", global_broker):
        await ks._refresh_pnl_from_account()

    assert ks.daily_realized_pnl == -3000.0
    assert ks.daily_unrealized_pnl == -500.0
    assert ks.kill_switch_pnl == pytest.approx(-3500.0)


@pytest.mark.asyncio
async def test_persist_false_skips_db_writes():
    """
    persist=False instances must not write to daily_state. The DB row is
    keyed only on state_date, so a non-persisting instance prevents
    cross-account flag collisions.
    """
    ks = KillSwitch(broker=_FakeBroker(0.0, 0.0, 80000.0), persist=False)
    fail_db = MagicMock(side_effect=AssertionError("DB must not be touched"))
    with patch("risk.kill_switch.db", new=SimpleNamespace(execute=fail_db, fetchrow=fail_db)):
        # All persistence methods must return without touching the DB.
        await ks.load_state()
        await ks._persist_triggered()
        await ks.daily_reset()
    assert ks.triggered is False


@pytest.mark.asyncio
async def test_evaluate_refreshes_and_returns_triggered_flag():
    """evaluate() is the public entry point used by index_reaction polling."""
    breaching = _FakeBroker(realized=-5000.0, unrealized=0.0, equity=80000.0)
    ks = KillSwitch(broker=breaching, persist=False, name="test_account")

    with patch("risk.kill_switch.settings") as mock_settings:
        mock_settings.risk.daily_loss_cap_pct = 0.05  # cap = $4000 on $80k
        mock_settings.is_paper = False
        result = await ks.evaluate()

    assert result is True
    assert ks.triggered is True
    assert ks.daily_realized_pnl == -5000.0


@pytest.mark.asyncio
async def test_evaluate_returns_false_when_within_cap():
    """evaluate() must not flip the trigger when broker P&L is within cap."""
    safe = _FakeBroker(realized=-1000.0, unrealized=-200.0, equity=80000.0)
    ks = KillSwitch(broker=safe, persist=False, name="test_account")

    with patch("risk.kill_switch.settings") as mock_settings:
        mock_settings.risk.daily_loss_cap_pct = 0.05  # cap = $4000
        mock_settings.is_paper = False
        result = await ks.evaluate()

    assert result is False
    assert ks.triggered is False
    assert ks.kill_switch_pnl == pytest.approx(-1200.0)


def test_reset_state_clears_triggered_flag_and_pnl():
    """
    Day-rollover reset path: the in-memory state must clear so a breach on
    one trading day doesn't lock out entries on the next. The synchronous
    reset_state() is the hook callers use from non-async paths.
    """
    ks = KillSwitch(broker=_FakeBroker(0.0, 0.0, 80000.0), persist=False)
    ks.daily_realized_pnl = -2500.0
    ks.daily_unrealized_pnl = -500.0
    ks.triggered = True

    ks.reset_state()

    assert ks.triggered is False
    assert ks.daily_realized_pnl == 0.0
    assert ks.daily_unrealized_pnl == 0.0
    assert ks.kill_switch_pnl == 0.0
